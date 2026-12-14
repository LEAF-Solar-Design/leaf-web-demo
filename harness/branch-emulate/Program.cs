// branch-emulate: compiles an authored Branch (AutoCAD) cad-tool-package with Branch's own ScriptHost compiler
// (V1-V18 package validation, API allowlist scan, BudgetRewriter, collectible load context) and runs the unmodified
// main.csx against Leaf.AutoCAD.Emulator on Linux .NET 8 (Studio Test tool, contract leaf.host-run/v1, target "branch").
//
// Usage: check <pkgdir>  |  run <pkgdir> [args.json] [--seed <seed.json>] --emulate
// Output: exactly one JSON line on stdout. Exit 0 = ok, 1 = the package or the tool failed, 2 = usage.
//   run:   {"ok", "mode": "emulate", "tool", "version", "decision", "ms", "elements", "delta", "plan_lines",
//           "fidelity", "returned", "log", "diagnostics"} (failures add "error" and keep whatever the emulator saw).
//   check: {"ok", "mode": "check", "tool", "version", "decision", "diagnostics"}.
//
// Hardening contract: every input is bounded before it is read (<= 64 package files, <= 4 MiB of package text,
// <= 1 MiB each of args and seed JSON, JSON depth <= 64); the run has the manifest's timeout_ms as both a
// cancellation deadline and a ToolBudget step deadline; a tool that swallows the emulator's cap exception still
// fails closed; any exception becomes a coded failure line, never a stack trace on stdout.
using System;
using System.Buffers;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Runtime.Loader;
using System.Text;
using System.Text.Json.Nodes;
using System.Text.RegularExpressions;
using System.Threading;
using Autodesk.AutoCAD.ApplicationServices;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.EditorInput;
using Autodesk.AutoCAD.Runtime;
using Leaf.AutoCAD.Emulator;
using LeafSolarDesign.ScriptHost;
using LeafSolarDesign.ScriptHost.Compile;
using LeafSolarDesign.ScriptHost.Package;
using Microsoft.CodeAnalysis;
using Microsoft.CodeAnalysis.CSharp;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;

namespace LeafAutomation.BranchEmulate
{
    public static class Program
    {
        private const string EmulateFlag = "--emulate";
        private const string SeedFlag = "--seed";
        private const string CommandFlag = "--command";
        private const string ArgsFile = "_args.json";
        private const string SeedFile = "_seed.json";
        private const int MaxFiles = 64;
        private const long MaxPackageBytes = 4L * 1024 * 1024;
        private const long MaxArgsBytes = 1L << 20;
        private const long MaxSeedBytes = 1L << 20;
        private const int MaxJsonDepth = 64;
        private const int MaxReturnedChars = 64 * 1024;
        private const int MaxDiagnostics = 50;
        private const int DefaultTimeoutMs = 60_000;
        private const int MaxCachedScripts = 16;
        // C# compiler ids that mean "the emulator lacks this allowlisted type or member" for a package that already
        // compiled against the real AutoCAD references at authoring time.
        private static readonly HashSet<string> MissingApiIds = new HashSet<string>(StringComparer.Ordinal)
            { "CS0117", "CS0234", "CS0246", "CS0426", "CS0619", "CS1061", "CS1501", "CS1503", "CS1729", "CS7036" };
        private static readonly Regex DiagnosticRx = new Regex(@"^(?<file>[^()]{1,200})\((?<line>\d{1,9}),\d{1,9}\): (?<code>[A-Za-z0-9_.-]{1,64}): (?<message>.*)$",
            RegexOptions.CultureInvariant | RegexOptions.Singleline);

        // Geometry is allowed as a whole namespace. Public type names from the locked
        // 2025 reference assemblies keep spelling errors out of the fidelity map.
        private const string GeometryTypes = @"
            Vector3dCollection Vector3d DoubleCollection Curve3d Surface IntegerCollection Point2dCollection
            Point2d Vector2dCollection IntPtrCollection UInt32Collection Int32Collection Tolerance Matrix2d
            Line2d Vector2d PlanarEntity Matrix3d Point3d Plane CoordinateSystem3d Line3d Matrix3dBuilder
            Scale3d Point3dCollection DoubleCollectionEnumerator Curve2dCollection Line2dCollection LineSegment2d
            CircularArc2d LineSegment3d CircularArc3d KnotCollection Interval KnotParameterizationEnum
            IntegerCollectionEnumerator Vector3dCollectionEnumerator Entity3d PointOnCurve3d BoundBlock3d
            OffsetCurveExtensionType IntPtrCollectionEnumerator UInt32CollectionEnumerator Curve2d Entity2d
            PointOnCurve2d BoundBlock2d Scale2d GeoDataLonLatAltInfo SplineEntity3d EllipticalArc3d LinearEntity3d
            NurbCurve3dFitData NurbCurve3dData NurbCurve3d PolylineCurve3d ExternalEntityKind ClipError
            ClipCondition ErrorCondition Matrix2dInfo CoordinateSystem2d Matrix2dBuilder Point2dCollectionEnumerator
            Vector2dCollectionEnumerator PointOnSurface PlanarEquationCoefficients BoundedPlane Int32CollectionEnumerator
            LinearEntity2d AugmentedPolylineCurve3d ClipBoundary2dData ClipBoundary2d CompositeParameter
            CompositeCurve2d CompositeCurve3d Cone SplineEntity2d CubicSplineCurve2d CubicSplineCurve3d
            PointEntity2d EllipticalArc2d ExternalCurve2d NurbCurve2d OffsetCurve2d PointEntity3d OffsetCurve3d
            ExternalCurve3d Position3d CurveBoundaryData CurveBoundary CurveCurveIntersector2d CurveCurveIntersector3d
            Cylinder ExternalSurface ExternalBoundedSurface NurbCurve2dFitData NurbCurve2dData PolylineCurve2d
            Ray2d Ray3d NurbSurfaceDefinition NurbSurface OffsetSurface Position2d Sphere Torus
            SurfaceSurfaceIntersectorConfigurations SurfaceSurfaceIntersectorConfiguration SurfaceSurfaceIntersectorType
            SurfaceSurfaceIntersector Curve3dCollection";
        private static readonly Lazy<Dictionary<string, string>> MissingTypes = new(BuildParityMap);

        private static Dictionary<string, string> BuildParityMap()
        {
            const string db = "Autodesk.AutoCAD.DatabaseServices.";
            const string geometry = "Autodesk.AutoCAD.Geometry";
            var policy = ApiAllowlist.Policy;
            var names = policy.AllowedTypes.Concat(policy.MemberTypes).Where(t => t.StartsWith(db, StringComparison.Ordinal));
            if (policy.AllowedNamespaces.Contains(geometry))
                names = names.Concat(GeometryTypes.Split((char[])null, StringSplitOptions.RemoveEmptyEntries)
                    .Select(t => geometry + "." + t));
            return names.Distinct().Where(t => !policy.DeniedTypes.Contains(t) && typeof(Database).Assembly.GetType(t) == null)
                .ToDictionary(t => t.Substring(t.LastIndexOf('.') + 1), t => t.Substring(0, t.LastIndexOf('.')), StringComparer.Ordinal);
        }

        // Only downgrade a pure set of missing-type errors. Scanner rejections, unknown
        // types, unrelated namespaces and mixed compile errors retain their original result.
        private static bool FidelityOnly(IEnumerable<string> diagnostics, ToolPackage package, JsonObject result)
        {
            var names = new HashSet<string>(StringComparer.Ordinal);
            var imports = new Dictionary<string, HashSet<string>>(StringComparer.Ordinal);
            IReadOnlyDictionary<string, byte[]> files = null;
            foreach (var diagnostic in diagnostics)
            {
                var m = DiagnosticRx.Match(diagnostic);
                var code = m.Groups["code"].Value;
                // Static references such as DxfCode.Text bind as missing identifiers.
                if (code != "CS0246" && code != "CS0234" && code != "CS0103") return false;
                var parts = m.Groups["message"].Value.Split('\'');
                if (parts.Length < 3 || !MissingTypes.Value.TryGetValue(parts[1], out var ns)) return false;
                if (code == "CS0234")
                {
                    if (parts.Length < 5 || parts[3] != ns) return false;
                }
                else
                {
                    var file = m.Groups["file"].Value;
                    if (!imports.TryGetValue(file, out var namespaces))
                    {
                        files ??= package.Files;
                        if (!files.TryGetValue(file, out var bytes)) return false;
                        var root = SyntaxFactory.ParseCompilationUnit(Encoding.UTF8.GetString(bytes),
                            options: new CSharpParseOptions(kind: Microsoft.CodeAnalysis.SourceCodeKind.Script));
                        imports[file] = namespaces = root.Usings.Where(u => u.Alias == null && u.Name != null)
                            .Select(u => u.Name.ToString().Replace("global::", "")).ToHashSet(StringComparer.Ordinal);
                    }
                    if (!namespaces.Contains(ns)) return false;
                }
                names.Add(parts[1]);
            }
            if (names.Count == 0) return false;
            var notes = new JsonArray();
            foreach (var name in names.Take(64))
                notes.Add(new JsonObject { ["code"] = "fidelity_limited", ["message"] = "not emulated: " + name });
            result["ok"] = true;
            result["decision"] = "compiled";
            result["diagnostics"] = new JsonArray();
            result["fidelity"] = notes;
            if ((string)result["mode"] == "emulate")
            {
                result["ms"] = 0;
                result["elements"] = new JsonArray();
                result["delta"] = new JsonObject { ["created"] = new JsonArray(), ["updated"] = new JsonArray(), ["erased"] = new JsonArray() };
                result["plan_lines"] = new JsonArray();
                result["returned"] = null;
                result["log"] = new JsonArray();
            }
            return true;
        }

        public static int Main(string[] args)
        {
            if (args?.Contains("--server") == true)
            {
                try { return Serve(args); }
                catch (UsageException ex)
                {
                    Console.WriteLine(new JsonObject { ["ok"] = false, ["error"] = "usage", ["message"] = ex.Message }.ToJsonString());
                    return 2;
                }
            }
            var result = new JsonObject();
            int exit;
            try { exit = Run(args ?? Array.Empty<string>(), result); }
            catch (UsageException ex)
            {
                result = new JsonObject { ["ok"] = false, ["error"] = "usage", ["message"] = ex.Message };
                exit = 2;
            }
            catch (Exception ex)
            {
                // Last resort: a host defect still answers with one coded line, never a stack trace.
                var failed = new JsonObject { ["ok"] = false, ["error"] = "host_error", ["message"] = Clip(ex.GetType().Name + ": " + ex.Message, 500) };
                foreach (var key in new[] { "mode", "tool", "version" })
                    if (result[key] is JsonNode value) failed[key] = value.DeepClone();
                result = failed;
                exit = 1;
            }
            Console.Out.WriteLine(result.ToJsonString());
            Console.Out.Flush();
            return exit;
        }

        private sealed class UsageException : Exception
        {
            internal UsageException(string message) : base(message) { }
        }

        private static int Run(string[] argv, JsonObject result, ScriptCompiler compiler = null,
            ReferenceSet refs = null, LinkedList<string> lru = null,
            Dictionary<string, (LinkedListNode<string> Node, CompiledScript Script)> cache = null)
        {
            const string usage = "usage: check <pkgdir> | run <pkgdir> [args.json] [--seed <seed.json>] [--command <name>] --emulate";
            bool emulate = false;
            string seedPath = null;
            string commandName = null;
            var pos = new List<string>();
            for (int i = 0; i < argv.Length; i++)
            {
                if (argv[i] == EmulateFlag) { if (emulate) throw new UsageException(usage); emulate = true; }
                else if (argv[i] == SeedFlag)
                {
                    if (seedPath != null || i + 1 >= argv.Length) throw new UsageException(usage);
                    seedPath = argv[++i];
                }
                else if (argv[i] == CommandFlag)
                {
                    if (commandName != null || i + 1 >= argv.Length) throw new UsageException(usage);
                    commandName = argv[++i];
                }
                else pos.Add(argv[i]);
            }
            if (pos.Count < 2 || pos.Count > 3) throw new UsageException(usage);
            var mode = pos[0];
            if (mode == "check" ? (emulate || seedPath != null || commandName != null || pos.Count != 2) : (mode != "run" || !emulate))
                throw new UsageException(usage);
            result["ok"] = false;
            result["mode"] = mode == "run" ? "emulate" : "check";
            if (commandName != null)
                return RunCommand(Path.GetFullPath(pos[1]), commandName, pos.Count > 2 ? pos[2] : null, seedPath, new AutoCadEmulator(), result);

            // ---- package ---------------------------------------------------------------------------------------
            ToolPackage package;
            try { package = ReadPackage(Path.GetFullPath(pos[1])); }
            catch (Exception ex) when (ex is IOException || ex is UnauthorizedAccessException || ex is InvalidDataException
                || ex is ArgumentException || ex is NotSupportedException || ex is DecoderFallbackException)
            {
                return Fail(result, "malformed", "package_unreadable", new[] { ex.Message });
            }
            var validation = PackageValidator.Validate(package);
            var manifest = validation.Manifest;
            if (manifest?["name"] is JValue name && name.Type == JTokenType.String) result["tool"] = (string)name;
            if (manifest?["version"] is JValue version && version.Type == JTokenType.String) result["version"] = (string)version;
            if (!validation.Ok) return Fail(result, "malformed", "malformed", validation.Failures);

            var emulator = new AutoCadEmulator();
            CompileResult compiled;
            try
            {
                var digest = PackageIdentity.Digest(package);
                compiled = (compiler ?? new ScriptCompiler()).Compile(new CompileRequest(digest, package.Files,
                    manifest["capabilities"].Values<string>().ToArray(), refs ?? ReferenceSet.ForCurrentProcess()));
                if (cache != null && compiled.Decision == ToolDecision.Accept)
                {
                    if (cache.TryGetValue(digest, out var existing)) lru.Remove(existing.Node);
                    var node = lru.AddLast(digest);
                    cache[digest] = (node, compiled.Script);
                    if (cache.Count > MaxCachedScripts)
                    {
                        var oldest = lru.First.Value;
                        lru.RemoveFirst();
                        cache[oldest].Script.Dispose();
                        cache.Remove(oldest);
                    }
                }
            }
            catch (Exception ex) when (!(ex is OutOfMemoryException))
            {
                return Fail(result, "compile_failed", "compile_failed", new[] { "main.csx(1,1): compile: " + ex.Message });
            }
            try
            {
                if (compiled.Decision != ToolDecision.Accept)
                {
                    var code = ToolDecisions.Code(compiled.Decision);
                    if (compiled.Decision == ToolDecision.CompileFailed && FidelityOnly(compiled.Diagnostics, package, result))
                        return 0;
                    var missing = compiled.Decision == ToolDecision.CompileFailed
                        && compiled.Diagnostics.Any(d => DiagnosticRx.Match(d) is Match m && m.Success && MissingApiIds.Contains(m.Groups["code"].Value));
                    if (missing)
                    {
                        foreach (var d in compiled.Diagnostics.Take(8))
                            emulator.Note("unsupported_api", "Studio's AutoCAD emulator does not provide: " + d);
                        result["fidelity"] = emulator.SnapshotFidelity();
                    }
                    return Fail(result, code, missing ? "unsupported_api" : code, compiled.Diagnostics);
                }
                result["decision"] = "compiled";
                result["diagnostics"] = new JsonArray();
                if (mode == "check") { result["ok"] = true; return 0; }
                return Execute(compiled.Script, manifest, pos.Count > 2 ? pos[2] : null, seedPath, emulator, result);
            }
            finally { if (cache == null) compiled.Script?.Dispose(); }
        }

        private static int Serve(string[] argv)
        {
            const string usage = "usage: --server [--idle-ms <100..3600000>] [--max-requests <1..10000>]";
            int idleMs = 300_000, maxRequests = 500;
            bool idleSeen = false, maxSeen = false;
            if (argv.Length == 0 || argv[0] != "--server") throw new UsageException(usage);
            for (int i = 1; i < argv.Length; i++)
            {
                if (argv[i] == "--idle-ms" && !idleSeen && i + 1 < argv.Length
                    && int.TryParse(argv[++i], out var value) && value >= 100 && value <= 3_600_000)
                { idleMs = value; idleSeen = true; }
                else if (argv[i] == "--max-requests" && !maxSeen && i + 1 < argv.Length
                    && int.TryParse(argv[++i], out var count) && count >= 1 && count <= 10_000)
                { maxRequests = count; maxSeen = true; }
                else throw new UsageException(usage);
            }
            using var input = new StreamReader(Console.OpenStandardInput(), new UTF8Encoding(false, true));
            using var protocolOut = new StreamWriter(Console.OpenStandardOutput(), new UTF8Encoding(false)) { NewLine = "\n", AutoFlush = true };
            Console.SetOut(TextWriter.Null);
            protocolOut.WriteLine("{\"ready\":true,\"protocol\":1}");
            var compiler = new ScriptCompiler();
            var refs = ReferenceSet.ForCurrentProcess();
            var lru = new LinkedList<string>();
            var cache = new Dictionary<string, (LinkedListNode<string> Node, CompiledScript Script)>(StringComparer.Ordinal);
            try
            {
                for (int handled = 0; handled < maxRequests; handled++)
                {
                    var read = input.ReadLineAsync();
                    if (System.Threading.Tasks.Task.WhenAny(read, System.Threading.Tasks.Task.Delay(idleMs)).GetAwaiter().GetResult() != read) return 0;
                    var line = read.GetAwaiter().GetResult();
                    if (line == null) return 0;
                    string dir, argsPath, seedPath, command = null;
                    try
                    {
                        if (line.Length > 65_536) throw new FormatException();
                        var doc = JObject.Parse(line);
                        if (doc.Properties().Any(p => p.Name != "dir" && p.Name != "argsPath" && p.Name != "seedPath" && p.Name != "command")
                            || doc["dir"]?.Type != JTokenType.String || string.IsNullOrWhiteSpace((string)doc["dir"])
                            || (doc["argsPath"] != null && doc["argsPath"].Type != JTokenType.String && doc["argsPath"].Type != JTokenType.Null)
                            || (doc["seedPath"] != null && doc["seedPath"].Type != JTokenType.String && doc["seedPath"].Type != JTokenType.Null)
                            || (doc["command"] != null && doc["command"].Type != JTokenType.String && doc["command"].Type != JTokenType.Null)) throw new FormatException();
                        dir = (string)doc["dir"]; argsPath = (string)doc["argsPath"]; seedPath = (string)doc["seedPath"];
                        command = (string)doc["command"];
                    }
                    catch
                    {
                        protocolOut.WriteLine("{\"ok\":false,\"mode\":\"emulate\",\"error\":\"invalid_request\"}");
                        return 1;
                    }
                    var result = new JsonObject();
                    try
                    {
                        var runArgs = new List<string> { "run", dir };
                        if (argsPath != null) runArgs.Add(argsPath);
                        if (seedPath != null) { runArgs.Add("--seed"); runArgs.Add(seedPath); }
                        if (!string.IsNullOrWhiteSpace(command))
                        { runArgs.Add(CommandFlag); runArgs.Add(command); }
                        runArgs.Add("--emulate");
                        Run(runArgs.ToArray(), result, compiler, refs, lru, cache);
                    }
                    catch (Exception ex)
                    {
                        result = new JsonObject { ["ok"] = false, ["mode"] = "emulate", ["error"] = "host_error",
                            ["message"] = Clip(ex.GetType().Name + ": " + ex.Message, 500) };
                    }
                    protocolOut.WriteLine(result.ToJsonString());
                    var error = (string)result["error"];
                    if (error == "emulator_cap_exceeded" || error == "timeout" || error == "host_error") return 0;
                }
                return 0;
            }
            finally { foreach (var entry in cache.Values) entry.Script.Dispose(); }
        }

        private static int Execute(CompiledScript script, JObject manifest, string argsPath, string seedPath,
            AutoCadEmulator emulator, JsonObject result)
        {
            // ---- inputs ----------------------------------------------------------------------------------------
            JObject args;
            try { args = argsPath == null ? new JObject() : ReadArgs(argsPath); }
            catch (Exception ex) when (IsInputError(ex))
            {
                return Fail(result, "compiled", "invalid_args", new[] { ex.Message });
            }
            try { if (seedPath != null) emulator.Seed(ReadSeed(seedPath)); }
            catch (EmulatorCapExceededException)
            {
                return Fail(result, "compiled", "emulator_cap_exceeded", new[] { "drawing_seed exceeds the emulator caps" }, emulator);
            }
            catch (Exception ex) when (IsInputError(ex))
            {
                return Fail(result, "compiled", "invalid_drawing_seed", new[] { ex.Message });
            }

            // ---- run -------------------------------------------------------------------------------------------
            int timeoutMs = manifest["timeout_ms"] is JValue t && t.Type == JTokenType.Integer ? (int)Math.Clamp((long)t, 1, 600_000) : DefaultTimeoutMs;
            var log = new BoundedLog();
            var sw = Stopwatch.StartNew();
            string error = null;
            object returned = null;
            JsonNode promptsNode = args["__prompts"] != null ? JsonNode.Parse(args["__prompts"].ToString(Formatting.None)) : null;
            using (emulator.BindSession(log.Info, promptsNode))
            using (var cts = new CancellationTokenSource(timeoutMs))
            {
                var context = new EmulatedToolContext(emulator, args, log, cts.Token);
                try
                {
                    using (LeafSolarDesign.ScriptHost.Run.ToolBudget.Begin(sw, TimeSpan.FromMilliseconds(timeoutMs)))
                    {
                        var task = script.Entry(new ToolGlobals { Ctx = context }, cts.Token);
                        if (!task.Wait(timeoutMs + 1_000)) error = "timeout";
                        else returned = task.Result;
                    }
                }
                catch (Exception raw)
                {
                    var ex = raw is AggregateException agg && agg.InnerException != null ? agg.GetBaseException() : raw;
                    switch (ex)
                    {
                        case EmulatorCapExceededException _:
                            error = "emulator_cap_exceeded";
                            break;
                        case EmulatorPromptRequiredException promptEx:
                            error = "prompt_required";
                            result["prompt"] = PromptJson(promptEx);
                            break;
                        case EmulatorUnsupportedApiException unsupported:
                            error = "unsupported_api";
                            emulator.Note("unsupported_api", "Studio's AutoCAD emulator does not provide " + unsupported.Member + ".");
                            break;
                        // Leaf_RectGrid rejects an empty fit before the placement loop.
                        // Never forward arbitrary exception text to Studio.
                        case ArgumentException fit when fit.Message == "no whole cell fits inside the inset":
                            error = "grid_no_fit";
                            break;
                        case ArgumentException offset when offset.Message == "offset violates boundary containment":
                            error = "offset_outside_boundary";
                            break;
                        case ArgumentException setback when setback.Message == "setback requires distinct layers and a positive finite distance":
                            error = "invalid_setback";
                            break;
                        case ArgumentException ring when ring.Message == "degenerate or self-intersecting ring":
                            error = "invalid_boundary";
                            break;
                        case OperationCanceledException _:
                        case LeafSolarDesign.ScriptHost.Run.ToolBudgetExceededException _:
                            error = "timeout";
                            break;
                        default:
                            error = "script_error";
                            log.Error(ex.GetType().Name + ": " + ex.Message);
                            break;
                    }
                }
            }
            sw.Stop();
            // A tool that swallowed the cap exception still fails closed.
            if (emulator.CapExceeded) error = "emulator_cap_exceeded";
            result["ms"] = sw.ElapsedMilliseconds;

            // ---- report ----------------------------------------------------------------------------------------
            var (elements, delta) = emulator.Snapshot();
            var planLines = emulator.PlanLines();
            if (error == "emulator_cap_exceeded")
                return Fail(result, "compiled", error, Array.Empty<string>(), emulator, log);
            result["elements"] = elements;
            result["delta"] = delta;
            result["plan_lines"] = planLines;
            result["returned"] = Returned(returned, emulator);
            result["log"] = log.ToJson();
            result["fidelity"] = emulator.SnapshotFidelity();
            if (error != null)
            {
                result["error"] = error;
                return 1;
            }
            result["ok"] = true;
            return 0;
        }

        private static JsonObject PromptJson(EmulatorPromptRequiredException ex)
        {
            var obj = new JsonObject
            {
                ["kind"] = ex.PromptKind,
                ["message"] = Clip(ex.PromptMessage, 300),
                ["index"] = ex.PromptIndex,
                ["keywords"] = new JsonArray(ex.Keywords.Take(20).Select(k => (JsonNode)Clip(k, 80)).ToArray()),
            };
            if (ex.DefaultValue is string s) obj["default"] = Clip(s, 200);
            else if (ex.DefaultValue is double d && double.IsFinite(d)) obj["default"] = d;
            else if (ex.DefaultValue is int n) obj["default"] = n;
            return obj;
        }

        private static readonly string[] BlockedCommandNamespaces =
        {
            "System.IO", "System.Net", "System.Diagnostics", "System.Runtime.InteropServices",
            "System.Reflection", "Microsoft.Win32", "System.Security.Cryptography",
        };

        private static int RunCommand(string sourceDir, string commandName, string argsPath, string seedPath,
            AutoCadEmulator emulator, JsonObject result)
        {
            result["tool"] = Clip(commandName, 128);
            result["version"] = "1.0.0";
            JObject args;
            try { args = argsPath == null ? new JObject() : ReadArgs(argsPath); }
            catch (Exception ex) when (IsInputError(ex))
            {
                return Fail(result, "malformed", "invalid_args", new[] { ex.Message });
            }
            try { if (seedPath != null) emulator.Seed(ReadSeed(seedPath)); }
            catch (EmulatorCapExceededException)
            {
                return Fail(result, "malformed", "emulator_cap_exceeded", new[] { "drawing_seed exceeds the emulator caps" }, emulator);
            }
            catch (Exception ex) when (IsInputError(ex))
            {
                return Fail(result, "malformed", "invalid_drawing_seed", new[] { ex.Message });
            }

            List<SyntaxTree> trees = new List<SyntaxTree>();
            try
            {
                var files = File.Exists(sourceDir)
                    ? new[] { sourceDir }
                    : Directory.GetFiles(sourceDir, "*.cs", SearchOption.AllDirectories);
                if (files.Length == 0 || files.Length > MaxFiles)
                    return Fail(result, "malformed", "package_unreadable", new[] { "Expected 1..64 .cs source files." });
                long totalBytes = 0;
                foreach (var file in files)
                {
                    var fi = new FileInfo(file);
                    totalBytes += fi.Length;
                    if (totalBytes > MaxPackageBytes)
                        return Fail(result, "malformed", "package_unreadable", new[] { "Source exceeds 4 MiB cap." });
                    var text = File.ReadAllText(file, new UTF8Encoding(false, true));
                    trees.Add(CSharpSyntaxTree.ParseText(text, path: Path.GetFileName(file)));
                }
            }
            catch (Exception ex) when (ex is IOException || ex is UnauthorizedAccessException || ex is DecoderFallbackException)
            {
                return Fail(result, "malformed", "package_unreadable", new[] { ex.Message });
            }

            var refs = new List<MetadataReference>();
            if (AppContext.GetData("TRUSTED_PLATFORM_ASSEMBLIES") is string tpa)
            {
                foreach (var path in tpa.Split(Path.PathSeparator, StringSplitOptions.RemoveEmptyEntries))
                    if (File.Exists(path)) refs.Add(MetadataReference.CreateFromFile(path));
            }
            else
            {
                refs.Add(MetadataReference.CreateFromFile(typeof(object).Assembly.Location));
                refs.Add(MetadataReference.CreateFromFile(typeof(Enumerable).Assembly.Location));
                refs.Add(MetadataReference.CreateFromFile(typeof(Database).Assembly.Location));
            }
            var compilation = CSharpCompilation.Create(
                "LeafCommand_" + Guid.NewGuid().ToString("N"),
                trees,
                refs,
                new CSharpCompilationOptions(OutputKind.DynamicallyLinkedLibrary, optimizationLevel: OptimizationLevel.Release));

            // Fail closed on forbidden host namespaces (IO, Net, Diagnostics, Interop, Reflection).
            foreach (var tree in trees)
            {
                var model = compilation.GetSemanticModel(tree);
                foreach (var node in tree.GetRoot().DescendantNodes())
                {
                    var sym = model.GetSymbolInfo(node).Symbol;
                    var ns = sym?.ContainingNamespace?.ToDisplayString() ?? "";
                    if (BlockedCommandNamespaces.Any(b => ns == b || ns.StartsWith(b + ".", StringComparison.Ordinal)))
                        return Fail(result, "rejected", "unsupported_api", new[] { $"Blocked API namespace: {ns}" });
                }
            }

            using var peStream = new MemoryStream();
            var emit = compilation.Emit(peStream);
            if (!emit.Success)
            {
                var diags = emit.Diagnostics.Where(d => d.Severity == DiagnosticSeverity.Error).Take(MaxDiagnostics)
                    .Select(d => d.ToString()).ToArray();
                return Fail(result, "compile_failed", "compile_failed", diags);
            }
            peStream.Position = 0;
            result["decision"] = "compiled";
            result["diagnostics"] = new JsonArray();

            var log = new BoundedLog();
            var sw = Stopwatch.StartNew();
            string error = null;
            var alc = new AssemblyLoadContext("branch-emulate-cmd", isCollectible: true);
            try
            {
                var asm = alc.LoadFromStream(peStream);
                MethodInfo targetMethod = null;
                foreach (var type in asm.GetTypes())
                {
                    foreach (var method in type.GetMethods(BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Instance | BindingFlags.Static))
                    {
                        var attrs = method.GetCustomAttributes<CommandMethodAttribute>(false);
                        if (attrs.Any(a => string.Equals(a.GlobalName, commandName, StringComparison.OrdinalIgnoreCase)))
                        {
                            targetMethod = method;
                            break;
                        }
                    }
                    if (targetMethod != null) break;
                }
                if (targetMethod == null)
                    return Fail(result, "compiled", "command_not_found", new[] { $"No [CommandMethod(\"{commandName}\")] method found." }, emulator, log);

                JsonNode promptsNode = args["__prompts"] != null ? JsonNode.Parse(args["__prompts"].ToString(Formatting.None)) : null;
                using (emulator.BindSession(log.Info, promptsNode))
                using (LeafSolarDesign.ScriptHost.Run.ToolBudget.Begin(sw, TimeSpan.FromMilliseconds(DefaultTimeoutMs)))
                {
                    var instance = targetMethod.IsStatic ? null : Activator.CreateInstance(targetMethod.DeclaringType);
                    targetMethod.Invoke(instance, null);
                }
            }
            catch (Exception raw)
            {
                var ex = raw is TargetInvocationException tie && tie.InnerException != null ? tie.InnerException : raw;
                switch (ex)
                {
                    case EmulatorCapExceededException _:
                        error = "emulator_cap_exceeded";
                        break;
                    case EmulatorPromptRequiredException promptEx:
                        error = "prompt_required";
                        result["prompt"] = PromptJson(promptEx);
                        break;
                    case EmulatorUnsupportedApiException unsupported:
                        error = "unsupported_api";
                        emulator.Note("unsupported_api", "Studio's AutoCAD emulator does not provide " + unsupported.Member + ".");
                        break;
                    case OperationCanceledException _:
                    case LeafSolarDesign.ScriptHost.Run.ToolBudgetExceededException _:
                        error = "timeout";
                        break;
                    default:
                        error = "script_error";
                        log.Error(ex.GetType().Name + ": " + ex.Message);
                        break;
                }
            }
            finally { alc.Unload(); }

            sw.Stop();
            if (emulator.CapExceeded) error = "emulator_cap_exceeded";
            result["ms"] = sw.ElapsedMilliseconds;
            var (elements, delta) = emulator.Snapshot();
            var planLines = emulator.PlanLines();
            if (error == "emulator_cap_exceeded")
                return Fail(result, "compiled", error, Array.Empty<string>(), emulator, log);
            result["elements"] = elements;
            result["delta"] = delta;
            result["plan_lines"] = planLines;
            result["returned"] = null;
            result["log"] = log.ToJson();
            result["fidelity"] = emulator.SnapshotFidelity();
            if (error != null)
            {
                result["error"] = error;
                return 1;
            }
            result["ok"] = true;
            return 0;
        }

        // ---- helpers -------------------------------------------------------------------------------------------

        private static int Fail(JsonObject result, string decision, string error, IEnumerable<string> diagnostics,
            AutoCadEmulator emulator = null, BoundedLog log = null)
        {
            result["ok"] = false;
            result["decision"] = decision;
            result["error"] = error;
            result["diagnostics"] = Diagnostics(diagnostics);
            if (emulator != null) result["fidelity"] = emulator.SnapshotFidelity();
            if (log != null) result["log"] = log.ToJson();
            return 1;
        }

        private static JsonArray Diagnostics(IEnumerable<string> lines)
        {
            var arr = new JsonArray();
            foreach (var line in lines.Take(MaxDiagnostics))
            {
                var m = DiagnosticRx.Match(line ?? "");
                if (m.Success && int.TryParse(m.Groups["line"].Value, out var at))
                    arr.Add(new JsonObject
                    {
                        ["code"] = m.Groups["code"].Value, ["file"] = Path.GetFileName(m.Groups["file"].Value),
                        ["line"] = at, ["message"] = Clip(m.Groups["message"].Value, 300),
                    });
                else
                {
                    var rule = Regex.Match(line ?? "", @"^(V\d{1,2}):");
                    arr.Add(new JsonObject
                    {
                        ["code"] = rule.Success ? rule.Groups[1].Value : "package", ["file"] = "tool.json", ["line"] = 0,
                        ["message"] = Clip(line ?? "", 300),
                    });
                }
            }
            return arr;
        }

        /// The package directory the harness materialized: tool.json, main.csx, lib/*.csx (plus the harness's own
        /// _args.json and _seed.json, which are not package files). Bounded before any file is read.
        private static ToolPackage ReadPackage(string dir)
        {
            if (!Directory.Exists(dir)) throw new IOException("package directory not found");
            var files = new Dictionary<string, byte[]>(StringComparer.Ordinal);
            long total = 0;
            var options = new EnumerationOptions { RecurseSubdirectories = true, AttributesToSkip = 0, MaxRecursionDepth = 8 };
            foreach (var path in Directory.EnumerateFiles(dir, "*", options))
            {
                var relative = Path.GetRelativePath(dir, path).Replace('\\', '/');
                if (relative == ArgsFile || relative == SeedFile) continue;
                var info = new FileInfo(path);
                if ((info.Attributes & FileAttributes.ReparsePoint) != 0) throw new IOException("package files must not be links: " + relative);
                if (files.Count >= MaxFiles) throw new IOException("V16: more than 64 files");
                total += info.Length;
                if (total > MaxPackageBytes) throw new IOException("V16: package exceeds 4 MiB");
                files.Add(relative, File.ReadAllBytes(path));
            }
            // V3 compares the package directory name with the manifest name; the harness dir is a temp name.
            string dirName = "package";
            if (files.TryGetValue("tool.json", out var manifestBytes))
            {
                try
                {
                    using var reader = new JsonTextReader(new StringReader(new UTF8Encoding(false, true).GetString(manifestBytes))) { MaxDepth = MaxJsonDepth };
                    if (JToken.ReadFrom(reader) is JObject m && m["name"] is JValue n && n.Type == JTokenType.String) dirName = (string)n;
                }
                catch (Exception ex) when (ex is JsonException || ex is DecoderFallbackException) { /* V1 reports it */ }
            }
            return PackageReader.FromFiles(dirName, files);
        }

        private static JObject ReadArgs(string path)
        {
            if (new FileInfo(path).Length > MaxArgsBytes) throw new InvalidOperationException("args.json exceeds 1 MiB");
            using var reader = new JsonTextReader(new StringReader(File.ReadAllText(path, new UTF8Encoding(false, true))))
                { MaxDepth = MaxJsonDepth, DateParseHandling = DateParseHandling.None };
            return JToken.ReadFrom(reader) as JObject ?? throw new InvalidOperationException("args.json must be a JSON object");
        }

        private static JsonObject ReadSeed(string path)
        {
            if (new FileInfo(path).Length > MaxSeedBytes) throw new FormatException("drawing_seed exceeds 1 MiB");
            var node = JsonNode.Parse(File.ReadAllText(path, new UTF8Encoding(false, true)), null,
                new System.Text.Json.JsonDocumentOptions { MaxDepth = MaxJsonDepth });
            return node as JsonObject ?? throw new FormatException("drawing_seed must be a JSON object");
        }

        /// The tool's return value as JSON, bounded; anything unserializable or oversize becomes null plus a note.
        private static JsonNode Returned(object value, AutoCadEmulator emulator)
        {
            if (value == null) return null;
            try
            {
                if (value is JToken token)
                {
                    var json = token.ToString(Formatting.None);
                    if (json.Length <= MaxReturnedChars) return JsonNode.Parse(json);
                }
                else
                {
                    var buffer = new ArrayBufferWriter<byte>();
                    using (var writer = new System.Text.Json.Utf8JsonWriter(buffer, new System.Text.Json.JsonWriterOptions
                    {
                        Indented = false,
                        Encoder = System.Text.Encodings.Web.JavaScriptEncoder.UnsafeRelaxedJsonEscaping,
                    }))
                    {
                        new LeafPorts.PortSerializer(writer).Write(value, 0);
                    }
                    if (buffer.WrittenCount <= MaxReturnedChars) return JsonNode.Parse(buffer.WrittenSpan);
                }
                emulator.Note("returned_truncated", "The tool's return value is over 64 KiB and is not shown.");
            }
            catch (Exception ex) when (ex is JsonException || ex is InvalidOperationException || ex is NotSupportedException
                || ex is System.Text.Json.JsonException || ex is ArgumentException || ex is LeafPorts.PortResultException)
            {
                emulator.Note("returned_unserializable", "The tool's return value could not be shown: " + Clip(ex.Message, 200));
            }
            return null;
        }

        private static bool IsInputError(Exception ex) => ex is IOException || ex is UnauthorizedAccessException
            || ex is FormatException || ex is JsonException || ex is System.Text.Json.JsonException
            || ex is InvalidOperationException || ex is ArgumentException || ex is DecoderFallbackException;

        private static string Clip(string s, int max) => s.Length > max ? s.Substring(0, max) : s;

        private sealed class BoundedLog : IToolLog
        {
            private const int MaxLines = 200;
            private const int MaxLineChars = 500;
            private readonly List<string> lines = new List<string>();
            private bool dropped;

            public void Info(string msg) => Add("info", msg);
            public void Warn(string msg) => Add("warn", msg);
            public void Error(string msg) => Add("error", msg);

            private void Add(string level, string msg)
            {
                lock (lines)
                {
                    if (lines.Count >= MaxLines) { dropped = true; return; }
                    lines.Add(Clip(level + ": " + (msg ?? ""), MaxLineChars));
                }
            }

            internal JsonArray ToJson()
            {
                lock (lines)
                {
                    var arr = new JsonArray(lines.Select(l => (JsonNode)l).ToArray());
                    if (dropped) arr.Add("warn: log truncated after 200 lines");
                    return arr;
                }
            }
        }

        /// Branch's IToolContext over the emulator. Ed is identity-only, as in AutoCAD under the allowlist;
        /// Service<T>() hosts nothing in Studio and says so.
        private sealed class EmulatedToolContext : IToolContext
        {
            private readonly AutoCadEmulator emulator;

            internal EmulatedToolContext(AutoCadEmulator emulator, JObject args, IToolLog log, CancellationToken cancel)
            {
                this.emulator = emulator;
                Args = args;
                Log = log;
                Cancel = cancel;
            }

            public Document Doc => emulator.Document;
            public Database Db => emulator.Database;
            public Editor Ed => emulator.Document.Editor;
            public JObject Args { get; }
            public IToolLog Log { get; }
            public CancellationToken Cancel { get; }
            public T Service<T>() => throw new EmulatorUnsupportedApiException("IToolContext.Service<" + typeof(T).Name + ">");
        }
    }
}
