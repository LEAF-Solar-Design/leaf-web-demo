using System;
using System.Collections;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Runtime.CompilerServices;
using System.Runtime.Loader;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;
using LeafSolarDesign.ScriptHost.Compile;
using Microsoft.CodeAnalysis;
using Microsoft.CodeAnalysis.CSharp;
using Microsoft.CodeAnalysis.CSharp.Syntax;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;

namespace LeafAutomation.ToolCheck.MathGeom
{
    public readonly struct Point2d
    {
        public static readonly Point2d Origin = new Point2d(0.0, 0.0);
        public double X { get; }
        public double Y { get; }
        public Point2d(double x, double y) { X = x; Y = y; }
        public double GetDistanceTo(Point2d other)
        {
            double dx = X - other.X, dy = Y - other.Y;
            return Math.Sqrt(dx * dx + dy * dy);
        }
        public Vector2d GetVectorTo(Point2d other) => new Vector2d(other.X - X, other.Y - Y);
        public static Vector2d operator -(Point2d a, Point2d b) => new Vector2d(a.X - b.X, a.Y - b.Y);
        public static Point2d operator +(Point2d a, Vector2d v) => new Point2d(a.X + v.X, a.Y + v.Y);
        public static Point2d operator -(Point2d a, Vector2d v) => new Point2d(a.X - v.X, a.Y - v.Y);
        public override string ToString() => "(" + X.ToString("G", CultureInfo.InvariantCulture) + "," + Y.ToString("G", CultureInfo.InvariantCulture) + ")";
    }

    public readonly struct Vector2d
    {
        public static readonly Vector2d XAxis = new Vector2d(1.0, 0.0);
        public static readonly Vector2d YAxis = new Vector2d(0.0, 1.0);
        public double X { get; }
        public double Y { get; }
        public Vector2d(double x, double y) { X = x; Y = y; }
        public double Length => Math.Sqrt(X * X + Y * Y);
        public Vector2d GetNormal()
        {
            double len = Length;
            return len > 1e-15 ? new Vector2d(X / len, Y / len) : new Vector2d(0.0, 0.0);
        }
        public double DotProduct(Vector2d other) => X * other.X + Y * other.Y;
        public Vector2d RotateBy(double angleRad)
        {
            double c = Math.Cos(angleRad), s = Math.Sin(angleRad);
            return new Vector2d(X * c - Y * s, X * s + Y * c);
        }
        public static Vector2d operator +(Vector2d a, Vector2d b) => new Vector2d(a.X + b.X, a.Y + b.Y);
        public static Vector2d operator -(Vector2d a, Vector2d b) => new Vector2d(a.X - b.X, a.Y - b.Y);
        public static Vector2d operator -(Vector2d a) => new Vector2d(-a.X, -a.Y);
        public static Vector2d operator *(Vector2d a, double s) => new Vector2d(a.X * s, a.Y * s);
        public static Vector2d operator *(double s, Vector2d a) => new Vector2d(a.X * s, a.Y * s);
        public static Vector2d operator /(Vector2d a, double s) => new Vector2d(a.X / s, a.Y / s);
    }

    public readonly struct Point3d
    {
        public static readonly Point3d Origin = new Point3d(0.0, 0.0, 0.0);
        public double X { get; }
        public double Y { get; }
        public double Z { get; }
        public Point3d(double x, double y, double z) { X = x; Y = y; Z = z; }
        public double DistanceTo(Point3d other)
        {
            double dx = X - other.X, dy = Y - other.Y, dz = Z - other.Z;
            return Math.Sqrt(dx * dx + dy * dy + dz * dz);
        }
        public Vector3d GetVectorTo(Point3d other) => new Vector3d(other.X - X, other.Y - Y, other.Z - Z);
        public static Vector3d operator -(Point3d a, Point3d b) => new Vector3d(a.X - b.X, a.Y - b.Y, a.Z - b.Z);
        public static Point3d operator +(Point3d a, Vector3d v) => new Point3d(a.X + v.X, a.Y + v.Y, a.Z + v.Z);
        public static Point3d operator -(Point3d a, Vector3d v) => new Point3d(a.X - v.X, a.Y - v.Y, a.Z - v.Z);
    }

    public readonly struct Vector3d
    {
        public static readonly Vector3d XAxis = new Vector3d(1.0, 0.0, 0.0);
        public static readonly Vector3d YAxis = new Vector3d(0.0, 1.0, 0.0);
        public static readonly Vector3d ZAxis = new Vector3d(0.0, 0.0, 1.0);
        public double X { get; }
        public double Y { get; }
        public double Z { get; }
        public Vector3d(double x, double y, double z) { X = x; Y = y; Z = z; }
        public double Length => Math.Sqrt(X * X + Y * Y + Z * Z);
        public Vector3d GetNormal()
        {
            double len = Length;
            return len > 1e-15 ? new Vector3d(X / len, Y / len, Z / len) : new Vector3d(0.0, 0.0, 0.0);
        }
        public double DotProduct(Vector3d other) => X * other.X + Y * other.Y + Z * other.Z;
        public Vector3d CrossProduct(Vector3d other) => new Vector3d(
            Y * other.Z - Z * other.Y,
            Z * other.X - X * other.Z,
            X * other.Y - Y * other.X);
        public static Vector3d operator +(Vector3d a, Vector3d b) => new Vector3d(a.X + b.X, a.Y + b.Y, a.Z + b.Z);
        public static Vector3d operator -(Vector3d a, Vector3d b) => new Vector3d(a.X - b.X, a.Y - b.Y, a.Z - b.Z);
        public static Vector3d operator -(Vector3d a) => new Vector3d(-a.X, -a.Y, -a.Z);
        public static Vector3d operator *(Vector3d a, double s) => new Vector3d(a.X * s, a.Y * s, a.Z * s);
        public static Vector3d operator *(double s, Vector3d a) => new Vector3d(a.X * s, a.Y * s, a.Z * s);
        public static Vector3d operator /(Vector3d a, double s) => new Vector3d(a.X / s, a.Y / s, a.Z / s);
    }
}

namespace LeafAutomation.ToolCheck
{
    /// <summary>
    /// Thread-static budget and recursion-depth guard injected only by MathBudgetRewriter.
    /// Direct references to MathBudget in user code are denied by ScanSafety before rewrite.
    /// </summary>
    public static class MathBudget
    {
        [ThreadStatic] private static int steps;
        [ThreadStatic] private static int depth;
        [ThreadStatic] private static CancellationToken cancel;
        private const int MaxSteps = 2_000_000;
        private const int MaxDepth = 256;

        internal static void Reset(CancellationToken token)
        {
            steps = 0;
            depth = 0;
            cancel = token;
        }

        public static void Tick()
        {
            int next = ++steps;
            if (next > MaxSteps) throw new OperationCanceledException("math self-test step limit exceeded");
            if ((next & 1023) == 0) cancel.ThrowIfCancellationRequested();
        }

        public static void Enter()
        {
            RuntimeHelpers.EnsureSufficientExecutionStack();
            Tick();
            if (++depth > MaxDepth) throw new OperationCanceledException("math self-test recursion depth limit exceeded");
        }

        public static void Exit()
        {
            if (depth > 0) depth--;
        }
    }

    public sealed class MathEvalLog
    {
        private readonly StringBuilder sb = new StringBuilder();
        private const int MaxLogChars = 2048;

        public void Info(string message)
        {
            if (string.IsNullOrEmpty(message) || sb.Length >= MaxLogChars) return;
            int room = MaxLogChars - sb.Length;
            if (sb.Length > 0 && room > 1) { sb.Append('\n'); room--; }
            if (message.Length <= room) sb.Append(message);
            else sb.Append(message, 0, Math.Max(0, room));
        }

        internal string Text => sb.ToString();
    }

    public sealed class MathEvalContext
    {
        public CancellationToken Cancel { get; }
        public MathEvalLog Log { get; }

        public MathEvalContext(CancellationToken cancel)
        {
            Cancel = cancel;
            Log = new MathEvalLog();
        }
    }

    public sealed class MathEvalGlobals
    {
        public MathEvalContext Ctx { get; }
        public MathEvalGlobals(MathEvalContext ctx) { Ctx = ctx; }
    }

    /// <summary>
    /// Host-free sandboxed pure-math C# evaluator for --eval-math.
    /// Enforces a strict default-deny Roslyn syntax + semantic allowlist BEFORE and AFTER rewrite,
    /// injects static ThreadStatic step/recursion guards into every loop and callable, loads zero AutoCAD DLLs,
    /// executes and serializes inside a bounded worker thread, and enforces an 8 KiB UTF-8 stdout cap.
    /// </summary>
    public static class MathEvaluator
    {
        private const int MaxRequestBytes = 512 * 1024;
        private const int MaxSourceBytes = 256 * 1024;
        private const int MaxEntryBytes = 16 * 1024;
        private const int MaxLibs = 16;
        private const int MaxStdoutBytes = 8192;
        private const int MaxFailStdoutBytes = 7168;
        private const int ExecutionTimeoutMs = 3800;
        private const string PreludePath = "lib/__leaf_math_std.csx";

        private static readonly Regex ValidLibName = new Regex("^[a-z0-9][a-z0-9-]*\\.csx$", RegexOptions.Compiled);
        // Reject BOM, bidi controls, Unicode line separators (U+0085, U+2028, U+2029), and non-ASCII Zs whitespace.
        private static readonly Regex ForbiddenChars = new Regex("[\ufeff\u202a-\u202e\u2066-\u2069\u0085\u2028\u2029]|(?![ ])\\p{Zs}", RegexOptions.Compiled);
        private static readonly Regex LineSplit = new Regex("\\r\\n|[\\r\\n\\u0085\\u2028\\u2029]", RegexOptions.Compiled);
        private static readonly Regex DirectiveLine = new Regex("^[ \\t\\f\\v\\p{Zs}]*#[ \\t\\p{Zs}]*([A-Za-z_][A-Za-z0-9_]*)", RegexOptions.Compiled);
        private static readonly Regex ValidLoadLine = new Regex("^[ \\t]*#load[ \\t]+\"(lib/[a-z0-9][a-z0-9-]*\\.csx)\"[ \\t]*$", RegexOptions.Compiled);
        private static readonly Regex AcadGeomUsing = new Regex("^([ \\t]*)using[ \\t]+Autodesk\\.AutoCAD\\.Geometry[ \\t]*;([ \\t]*(?://.*)?)$", RegexOptions.Compiled);

        private static readonly HashSet<string> ReservedIdentifiers = new HashSet<string>(StringComparer.Ordinal)
        {
            "Ctx",
            "MathBudget"
        };

        private static readonly HashSet<string> AllowedUsingNamespaces = new HashSet<string>(StringComparer.Ordinal)
        {
            "System",
            "System.Collections",
            "System.Collections.Generic",
            "System.Linq",
            "System.Text",
            "System.Globalization",
            "System.Threading",
            "LeafAutomation.ToolCheck.MathGeom"
        };

        private static readonly HashSet<string> DeniedNamespaces = new HashSet<string>(StringComparer.Ordinal)
        {
            "System.IO",
            "System.Net",
            "System.Diagnostics",
            "System.Reflection",
            "System.Runtime",
            "System.Security",
            "System.Threading.Tasks",
            "System.Timers",
            "System.Xml",
            "System.Web",
            "System.Data",
            "System.Management",
            "System.CodeDom",
            "System.Configuration",
            "System.Drawing",
            "Microsoft",
            "Autodesk",
            "Newtonsoft",
            "LeafSolarDesign"
        };

        private static readonly HashSet<string> DeniedTypes = new HashSet<string>(StringComparer.Ordinal)
        {
            "System.Environment",
            "System.AppDomain",
            "System.Activator",
            "System.Type",
            "System.Console",
            "System.GC",
            "System.Delegate",
            "System.MulticastDelegate",
            "System.MarshalByRefObject",
            "System.Random",
            "System.Threading.Thread",
            "System.Threading.ThreadPool",
            "System.Threading.Timer",
            "System.Threading.Monitor",
            "System.Threading.Mutex",
            "System.Threading.Semaphore",
            "System.Threading.ExecutionContext",
            "System.Threading.SynchronizationContext",
            "LeafAutomation.ToolCheck.Program",
            "LeafAutomation.ToolCheck.PortableProgram",
            "LeafAutomation.ToolCheck.MathEvaluator",
            "LeafAutomation.ToolCheck.MathBudget",
            "LeafAutomation.ToolCheck.SemanticTrapGate"
        };

        private static readonly HashSet<string> DeniedMembers = new HashSet<string>(StringComparer.Ordinal)
        {
            "System.Object.GetType",
            "System.Object.MemberwiseClone",
            "System.Delegate.CreateDelegate",
            "System.Delegate.DynamicInvoke",
            "System.Delegate.Method",
            "System.Threading.CancellationToken.Register",
            "System.Threading.CancellationToken.UnsafeRegister",
            "System.Threading.CancellationToken.WaitHandle",
            // H1 allocation-bomb defense in depth:
            "System.Array.Fill",
            "System.Array.Resize",
            "System.Array.CreateInstance",
            "System.String.PadLeft",
            "System.String.PadRight",
            "System.String..ctor",
            "System.Linq.Enumerable.Repeat",
            "System.Text.StringBuilder.EnsureCapacity",
            "System.Text.StringBuilder.Capacity",
            // L6 stacktrace / PDB path leak defense:
            "System.Exception.StackTrace",
            "System.Exception.ToString"
        };

        private static readonly HashSet<string> SyntheticBudgetMembers = new HashSet<string>(StringComparer.Ordinal)
        {
            "LeafAutomation.ToolCheck.MathBudget.Tick",
            "LeafAutomation.ToolCheck.MathBudget.Enter",
            "LeafAutomation.ToolCheck.MathBudget.Exit"
        };

        private static readonly HashSet<string> AllowedTypes = new HashSet<string>(StringComparer.Ordinal)
        {
            "System.Object",
            "System.Void",
            "System.ValueType",
            "System.Enum",
            "System.Boolean",
            "System.Byte",
            "System.SByte",
            "System.Int16",
            "System.UInt16",
            "System.Int32",
            "System.UInt32",
            "System.Int64",
            "System.UInt64",
            "System.Single",
            "System.Double",
            "System.Decimal",
            "System.Char",
            "System.String",
            "System.StringComparer",
            "System.StringComparison",
            "System.Math",
            "System.Array",
            "System.Convert",
            "System.Nullable",
            "System.Nullable`1",
            "System.Tuple",
            "System.Tuple`1",
            "System.Tuple`2",
            "System.Tuple`3",
            "System.Tuple`4",
            "System.Tuple`5",
            "System.Tuple`6",
            "System.Tuple`7",
            "System.Tuple`8",
            "System.ValueTuple",
            "System.ValueTuple`1",
            "System.ValueTuple`2",
            "System.ValueTuple`3",
            "System.ValueTuple`4",
            "System.ValueTuple`5",
            "System.ValueTuple`6",
            "System.ValueTuple`7",
            "System.ValueTuple`8",
            "System.IComparable",
            "System.IComparable`1",
            "System.IEquatable`1",
            "System.IDisposable",
            "System.IFormatProvider",
            "System.Comparison`1",
            "System.Predicate`1",
            "System.Func`1",
            "System.Func`2",
            "System.Func`3",
            "System.Func`4",
            "System.Func`5",
            "System.Action",
            "System.Action`1",
            "System.Action`2",
            "System.Action`3",
            "System.Exception",
            "System.ArgumentException",
            "System.ArgumentNullException",
            "System.ArgumentOutOfRangeException",
            "System.InvalidOperationException",
            "System.FormatException",
            "System.OverflowException",
            "System.OperationCanceledException",
            "System.NotSupportedException",
            "System.OutOfMemoryException",
            "System.Text.StringBuilder",
            "System.Globalization.CultureInfo",
            "System.Globalization.NumberStyles",
            "System.Collections.IEnumerable",
            "System.Collections.IEnumerator",
            "System.Linq.Enumerable",
            "System.Linq.IGrouping`2",
            "System.Linq.ILookup`2",
            "System.Linq.IOrderedEnumerable`1",
            "LeafAutomation.ToolCheck.MathEvalGlobals",
            "LeafAutomation.ToolCheck.MathEvalContext",
            "LeafAutomation.ToolCheck.MathEvalLog",
            "LeafAutomation.ToolCheck.MathGeom.Point2d",
            "LeafAutomation.ToolCheck.MathGeom.Vector2d",
            "LeafAutomation.ToolCheck.MathGeom.Point3d",
            "LeafAutomation.ToolCheck.MathGeom.Vector3d"
        };

        private static readonly HashSet<string> AllowedNamespaces = new HashSet<string>(StringComparer.Ordinal)
        {
            "System.Collections.Generic",
            "LeafAutomation.ToolCheck.MathGeom"
        };

        private static readonly HashSet<string> AllowedMembers = new HashSet<string>(StringComparer.Ordinal)
        {
            "System.Threading.CancellationToken.ThrowIfCancellationRequested",
            "System.Threading.CancellationToken.IsCancellationRequested",
            "System.Threading.CancellationToken.CanBeCanceled",
            "System.Threading.CancellationToken.None"
        };

        public static int Run(string requestPath, TextWriter stdout, TextWriter stderr)
        {
            var sw = Stopwatch.StartNew();
            try
            {
                var fi = new FileInfo(requestPath);
                if (!fi.Exists) return EmitFail(stdout, "malformed", new[] { "request file does not exist" }, sw);
                if (fi.Length > MaxRequestBytes) return EmitFail(stdout, "malformed", new[] { "request exceeds 512 KiB limit" }, sw);

                string raw = File.ReadAllText(requestPath, new UTF8Encoding(false, true));
                var req = JObject.Parse(raw);
                string code = req.Value<string>("code") ?? "";
                string entryExpr = (req.Value<string>("entry_expression") ?? "").Trim();
                if (string.IsNullOrEmpty(entryExpr))
                    return EmitFail(stdout, "malformed", new[] { "entry_expression is required" }, sw);
                if (Encoding.UTF8.GetByteCount(code) > MaxSourceBytes)
                    return EmitFail(stdout, "malformed", new[] { "code exceeds 256 KiB limit" }, sw);
                if (Encoding.UTF8.GetByteCount(entryExpr) > MaxEntryBytes)
                    return EmitFail(stdout, "malformed", new[] { "entry_expression exceeds 16 KiB limit" }, sw);

                var libs = new Dictionary<string, string>(StringComparer.Ordinal);
                if (req["libs"] is JObject libObj)
                {
                    int count = 0;
                    foreach (var prop in libObj.Properties())
                    {
                        count++;
                        if (count > MaxLibs)
                            return EmitFail(stdout, "malformed", new[] { "at most 16 lib modules allowed" }, sw);
                        string fname = prop.Name;
                        if (!ValidLibName.IsMatch(fname) || string.Equals(fname, "leaf-std.csx", StringComparison.OrdinalIgnoreCase))
                            return EmitFail(stdout, "malformed", new[] { "invalid lib name: " + fname }, sw);
                        if (prop.Value.Type != JTokenType.String)
                            return EmitFail(stdout, "malformed", new[] { "lib source must be string: " + fname }, sw);
                        string lsrc = prop.Value.Value<string>() ?? "";
                        if (Encoding.UTF8.GetByteCount(lsrc) > MaxSourceBytes)
                            return EmitFail(stdout, "malformed", new[] { "lib exceeds 256 KiB: " + fname }, sw);
                        libs["lib/" + fname] = lsrc;
                    }
                }

                // Validate hygiene and preprocess #load / using Autodesk.AutoCAD.Geometry.
                var sources = new Dictionary<string, string>(StringComparer.Ordinal);
                sources[PreludePath] = LeafMathStdCsx;
                sources["lib/leaf-std.csx"] = "// mapped to host-free leaf math prelude\n";

                var hygieneErrors = new List<string>();
                foreach (var kv in libs)
                {
                    sources[kv.Key] = PreprocessAndCheckHygiene(kv.Key, kv.Value, libs, hygieneErrors);
                }
                string cleanCode = PreprocessAndCheckHygiene("main.csx", code, libs, hygieneErrors);
                string cleanEntry = PreprocessAndCheckHygiene("entry", entryExpr, libs, hygieneErrors);
                if (hygieneErrors.Count > 0)
                    return EmitFail(stdout, "scan_failed", hygieneErrors, sw);

                string trimmedEntry = cleanEntry.Trim().TrimEnd(';').Trim();
                if (string.IsNullOrEmpty(trimmedEntry))
                    return EmitFail(stdout, "malformed", new[] { "entry_expression is empty" }, sw);

                string mainSource = "#load \"" + PreludePath + "\"\n" + cleanCode + "\nreturn (object)(" + trimmedEntry + ");\n";
                sources["main.csx"] = mainSource;

                var parseOpts = new CSharpParseOptions(kind: SourceCodeKind.Script);
                var mainTree = CSharpSyntaxTree.ParseText(mainSource, parseOpts, "main.csx");
                var compOpts = new CSharpCompilationOptions(
                    OutputKind.DynamicallyLinkedLibrary,
                    usings: new[] { "System", "System.Linq", "System.Collections.Generic", "LeafAutomation.ToolCheck.MathGeom" },
                    allowUnsafe: false,
                    sourceReferenceResolver: new InMemorySourceResolver(sources));

                var refs = MathReferences();
                var compilation = CSharpCompilation.CreateScriptCompilation(
                    "MathEval_" + Guid.NewGuid().ToString("N"),
                    mainTree,
                    refs,
                    compOpts,
                    returnType: typeof(object),
                    globalsType: typeof(MathEvalGlobals));

                // STRICT Roslyn syntax + semantic security scan BEFORE rewrite/emit!
                var scanFindings = ScanSafety(compilation, allowSyntheticBudget: false);
                if (scanFindings.Count > 0)
                    return EmitFail(stdout, "scan_failed", scanFindings, sw);

                var compileErrors = compilation.GetDiagnostics()
                    .Where(d => d.Severity == DiagnosticSeverity.Error)
                    .Select(FormatDiag)
                    .ToArray();
                if (compileErrors.Length > 0)
                    return EmitFail(stdout, "compile_failed", compileErrors, sw);

                // Rewrite all loops & callables to inject static ThreadStatic MathBudget guards.
                foreach (var st in compilation.SyntaxTrees)
                {
                    var sm = compilation.GetSemanticModel(st);
                    sources[st.FilePath] = new MathBudgetRewriter(sm).Visit(st.GetRoot()).ToFullString();
                }

                var rewrittenTree = CSharpSyntaxTree.ParseText(sources["main.csx"], parseOpts, "main.csx");
                var rewrittenComp = CSharpCompilation.CreateScriptCompilation(
                    "MathEvalRun_" + Guid.NewGuid().ToString("N"),
                    rewrittenTree,
                    refs,
                    compOpts.WithSourceReferenceResolver(new InMemorySourceResolver(sources)),
                    returnType: typeof(object),
                    globalsType: typeof(MathEvalGlobals));

                // M2: Rescan rewritten compilation before emit (allowing only synthetic MathBudget calls).
                var postScanFindings = ScanSafety(rewrittenComp, allowSyntheticBudget: true);
                if (postScanFindings.Count > 0)
                    return EmitFail(stdout, "scan_failed", postScanFindings, sw);

                using var peStream = new MemoryStream();
                var emit = rewrittenComp.Emit(peStream);
                if (!emit.Success)
                {
                    return EmitFail(stdout, "compile_failed",
                        emit.Diagnostics.Where(d => d.Severity == DiagnosticSeverity.Error).Select(FormatDiag), sw);
                }

                var entryMethod = rewrittenComp.GetEntryPoint(CancellationToken.None);
                peStream.Position = 0;

                // Execute AND serialize inside the bounded worker thread (M3: zero user code on main thread).
                var alc = new CollectibleMathLoadContext();
                try
                {
                    var asm = alc.LoadFromStream(peStream);
                    var type = asm.GetType(entryMethod.ContainingType.MetadataName, true);
                    var method = type.GetMethod(entryMethod.MetadataName,
                        BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Static);
                    var factory = (Func<object[], Task<object>>)method.CreateDelegate(typeof(Func<object[], Task<object>>));

                    using var cts = new CancellationTokenSource(ExecutionTimeoutMs);
                    var ctx = new MathEvalContext(cts.Token);
                    var globals = new MathEvalGlobals(ctx);
                    JToken serializedResult = null;
                    string capturedLog = "";
                    string errorDecision = null;
                    string errorDetail = null;
                    bool completed = false;

                    var worker = new Thread(() =>
                    {
                        try
                        {
                            MathBudget.Reset(cts.Token);
                            var task = factory(new object[] { globals, null });
                            object evalResult = task.GetAwaiter().GetResult();
                            int budgetNodes = 500;
                            serializedResult = SafeToJson(evalResult, asm, 0, ref budgetNodes);
                            capturedLog = ctx.Log.Text;
                            completed = true;
                        }
                        catch (OperationCanceledException oce)
                        {
                            errorDecision = "timeout";
                            errorDetail = oce.GetType() == typeof(OperationCanceledException) && !string.IsNullOrEmpty(oce.Message)
                                ? TruncateUtf8(oce.Message, 250)
                                : "math self-test exceeded execution limit";
                            completed = true;
                        }
                        catch (Exception ex)
                        {
                            var inner = ex is TargetInvocationException tie && tie.InnerException != null ? tie.InnerException : ex;
                            if (inner is OperationCanceledException oce)
                            {
                                errorDecision = "timeout";
                                errorDetail = oce.GetType() == typeof(OperationCanceledException) && !string.IsNullOrEmpty(oce.Message)
                                    ? TruncateUtf8(oce.Message, 250)
                                    : "math self-test exceeded execution limit";
                            }
                            else if (inner is InsufficientExecutionStackException)
                            {
                                errorDecision = "timeout";
                                errorDetail = "math self-test recursion depth limit exceeded";
                            }
                            else
                            {
                                errorDecision = "runtime_error";
                                string safeType = inner.GetType().Name;
                                string rawMsg = string.Equals(inner.GetType().Namespace, "System", StringComparison.Ordinal)
                                    ? (inner.Message ?? "")
                                    : "(script exception)";
                                errorDetail = safeType + ": " + TruncateUtf8(rawMsg, 250);
                            }
                            completed = true;
                        }
                    })
                    { IsBackground = true };

                    worker.Start();
                    if (!worker.Join(ExecutionTimeoutMs + 200))
                    {
                        cts.Cancel();
                        return EmitFail(stdout, "timeout", new[] { "math self-test exceeded execution limit" }, sw);
                    }

                    if (!completed || errorDecision != null)
                    {
                        return EmitFail(stdout, errorDecision ?? "timeout",
                            new[] { errorDetail ?? "math self-test exceeded execution limit" }, sw);
                    }

                    var payload = new JObject
                    {
                        ["schema"] = "leaf.eval-math.v1",
                        ["ok"] = true,
                        ["result"] = serializedResult ?? JValue.CreateNull(),
                        ["stdout"] = capturedLog,
                        ["ms"] = (int)sw.ElapsedMilliseconds
                    };
                    string json = payload.ToString(Formatting.None);
                    // M4: Enforce strict UTF-8 byte ceiling (<= 8192 bytes including trailing CRLF).
                    if (Encoding.UTF8.GetByteCount(json) > MaxStdoutBytes - 2)
                    {
                        string rawPreview = (serializedResult ?? JValue.CreateNull()).ToString(Formatting.None);
                        string compactLog = TruncateUtf8(capturedLog, 512);
                        int previewBytes = 3500;
                        do
                        {
                            var compact = new JObject
                            {
                                ["schema"] = "leaf.eval-math.v1",
                                ["ok"] = true,
                                ["result"] = new JObject
                                {
                                    ["truncated"] = true,
                                    ["preview"] = TruncateUtf8(rawPreview, previewBytes)
                                },
                                ["stdout"] = compactLog,
                                ["ms"] = (int)sw.ElapsedMilliseconds
                            };
                            json = compact.ToString(Formatting.None);
                            previewBytes = previewBytes / 2;
                        } while (Encoding.UTF8.GetByteCount(json) > MaxStdoutBytes - 2 && previewBytes >= 64);
                    }
                    stdout.WriteLine(json);
                    return 0;
                }
                finally
                {
                    alc.Unload();
                }
            }
            catch (Exception ex)
            {
                return EmitFail(stdout, "malformed", new[] { ex.GetType().Name + ": " + TruncateUtf8(ex.Message ?? "", 250) }, sw);
            }
        }

        private static string PreprocessAndCheckHygiene(string path, string source, Dictionary<string, string> libs, List<string> errors)
        {
            if (ForbiddenChars.IsMatch(source))
            {
                errors.Add(path + "(1,1): scan: forbidden BOM, bidirectional control, Unicode line separator, or non-ASCII whitespace");
                return source;
            }
            var lines = LineSplit.Split(source);
            for (int i = 0; i < lines.Length; i++)
            {
                string line = lines[i];
                var d = DirectiveLine.Match(line);
                if (d.Success)
                {
                    string kind = d.Groups[1].Value;
                    if (kind != "load")
                    {
                        errors.Add($"{path}({i + 1},1): scan: #{kind} directive is forbidden");
                        continue;
                    }
                    var lm = ValidLoadLine.Match(line);
                    if (!lm.Success)
                    {
                        errors.Add($"{path}({i + 1},1): scan: #load must name an existing lib/<file>.csx");
                        continue;
                    }
                    string target = lm.Groups[1].Value;
                    if (string.Equals(target, "lib/leaf-std.csx", StringComparison.OrdinalIgnoreCase))
                    {
                        lines[i] = "// host-free leaf-std math prelude already loaded";
                    }
                    else if (!libs.ContainsKey(target))
                    {
                        errors.Add($"{path}({i + 1},1): scan: #load target not staged: {target}");
                    }
                    continue;
                }
                if (AcadGeomUsing.IsMatch(line))
                {
                    lines[i] = "// mapped Autodesk.AutoCAD.Geometry -> host-free MathGeom";
                }
            }
            return string.Join("\n", lines);
        }

        private static IReadOnlyList<MetadataReference> MathReferences()
        {
            // Minimal pure-BCL + host-free MathEval types only. ZERO AutoCAD DLLs, ZERO IO/Net/Process refs!
            var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            var list = new List<MetadataReference>();
            void AddAsm(Assembly a)
            {
                if (a != null && !string.IsNullOrEmpty(a.Location) && seen.Add(a.Location))
                    list.Add(MetadataReference.CreateFromFile(a.Location));
            }
            AddAsm(typeof(object).Assembly);
            AddAsm(typeof(Enumerable).Assembly);
            AddAsm(typeof(MathEvalGlobals).Assembly);
            foreach (string name in new[] { "System.Runtime", "System.Collections", "System.Globalization" })
            {
                try { AddAsm(Assembly.Load(name)); } catch { /* merged in CoreLib on some platforms */ }
            }
            return list;
        }

        private static IReadOnlyList<string> ScanSafety(Compilation compilation, bool allowSyntheticBudget)
        {
            var findings = new SortedSet<string>(StringComparer.Ordinal);
            foreach (var tree in compilation.SyntaxTrees)
            {
                // L8: Ordinal match against trusted prelude path.
                if (string.Equals(tree.FilePath, PreludePath, StringComparison.Ordinal)) continue;
                var model = compilation.GetSemanticModel(tree);
                var root = tree.GetRoot();

                // M1 defense in depth: reject any Roslyn preprocessor directive other than #load.
                foreach (var trivia in root.DescendantTrivia())
                {
                    if (trivia.HasStructure && trivia.GetStructure() is DirectiveTriviaSyntax dir &&
                        !(dir is LoadDirectiveTriviaSyntax))
                    {
                        AddScan(findings, dir.GetLocation(), "forbidden directive", dir.ToString());
                    }
                }

                foreach (var tok in root.DescendantTokens())
                {
                    if (tok.IsKind(SyntaxKind.UnsafeKeyword) || tok.IsKind(SyntaxKind.FixedKeyword) ||
                        tok.IsKind(SyntaxKind.StackAllocKeyword) || tok.IsKind(SyntaxKind.ExternKeyword) ||
                        tok.IsKind(SyntaxKind.AsyncKeyword) || tok.IsKind(SyntaxKind.AwaitKeyword) ||
                        tok.IsKind(SyntaxKind.GotoKeyword))
                    {
                        AddScan(findings, tok.GetLocation(), "forbidden syntax", tok.ValueText);
                    }
                }

                foreach (var node in root.DescendantNodesAndSelf())
                {
                    if (node is PointerTypeSyntax) AddScan(findings, node.GetLocation(), "pointer type", node.ToString());
                    if (node is DestructorDeclarationSyntax) AddScan(findings, node.GetLocation(), "forbidden syntax", "finalizer");
                    if (node is RecordDeclarationSyntax) AddScan(findings, node.GetLocation(), "forbidden syntax", "record");
                    if (node is AttributeSyntax) AddScan(findings, node.GetLocation(), "forbidden syntax", "attribute");
                    if (node is TypeOfExpressionSyntax) AddScan(findings, node.GetLocation(), "denied syntax", "typeof");
                    if (node is SizeOfExpressionSyntax) AddScan(findings, node.GetLocation(), "denied syntax", "sizeof");

                    // H2: Forbid user declarations named Ctx or MathBudget (prevents shadowing).
                    CheckReservedDeclaration(node, findings);

                    if (node is UsingDirectiveSyntax u)
                    {
                        string ns = u.Name?.ToString() ?? "";
                        if (!AllowedUsingNamespaces.Contains(ns))
                            AddScan(findings, u.GetLocation(), "denied using", ns);
                        continue;
                    }
                    if (node is AssignmentExpressionSyntax assign &&
                        (assign.IsKind(SyntaxKind.AddAssignmentExpression) || assign.IsKind(SyntaxKind.SubtractAssignmentExpression)) &&
                        model.GetSymbolInfo(assign.Left).Symbol is IEventSymbol ev)
                    {
                        AddScan(findings, assign.GetLocation(), "event subscription", ev.ToDisplayString());
                    }

                    void CheckSym(ISymbol s) => CheckSymbol(s, node.GetLocation(), compilation, allowSyntheticBudget, findings);

                    if (node is CommonForEachStatementSyntax each)
                    {
                        var info = model.GetForEachStatementInfo(each);
                        CheckSym(info.GetEnumeratorMethod);
                        CheckSym(info.MoveNextMethod);
                        CheckSym(info.CurrentProperty);
                        CheckSym(info.DisposeMethod);
                    }
                    if (node is UsingStatementSyntax us)
                    {
                        if (us.Expression != null) CheckSym(model.GetTypeInfo(us.Expression).Type);
                        if (us.Declaration != null)
                            foreach (var v in us.Declaration.Variables)
                                CheckSym((model.GetDeclaredSymbol(v) as ILocalSymbol)?.Type);
                    }
                    if (node is ExpressionSyntax expr)
                    {
                        var conv = model.GetConversion(expr);
                        if (conv.IsUserDefined) CheckSym(conv.MethodSymbol);
                        if (expr.Parent is InitializerExpressionSyntax init && init.IsKind(SyntaxKind.CollectionInitializerExpression))
                        {
                            var addInfo = model.GetCollectionInitializerSymbolInfo(expr);
                            CheckSym(addInfo.Symbol);
                            foreach (var c in addInfo.CandidateSymbols) CheckSym(c);
                        }
                    }

                    // H1: Deny StringBuilder(int) / StringBuilder(int, int) capacity constructor overloads.
                    if (node is ObjectCreationExpressionSyntax oc &&
                        model.GetSymbolInfo(oc).Symbol is IMethodSymbol ctorSym &&
                        Canonical(ctorSym.ContainingType) == "System.Text.StringBuilder" &&
                        ctorSym.Parameters.Any(p => p.Type.SpecialType == SpecialType.System_Int32))
                    {
                        AddScan(findings, oc.GetLocation(), "denied member", "System.Text.StringBuilder(int)");
                    }

                    // H2/B1/BF-1/N1: Prevent implicit/chained constructor stack overflow via script-type creation
                    // anywhere inside a TypeDeclarationSyntax outside an instrumented callable body
                    // (covers field, event-field, property initializers, : this/base(...), and primary ctor base lists).
                    // Top-level script variable initializers remain allowed (N1).
                    if ((node is ObjectCreationExpressionSyntax || node is ImplicitObjectCreationExpressionSyntax) &&
                        IsInUninstrumentedTypeMemberInit(node))
                    {
                        var createdType = model.GetTypeInfo(node).Type;
                        if (createdType != null && createdType.Locations.Any(l => l.IsInSource && compilation.ContainsSyntaxTree(l.SourceTree)))
                            AddScan(findings, node.GetLocation(), "forbidden initializer", "constructing script type inside type initializer or constructor initializer");
                    }

                    if (!(node is ExpressionSyntax) && !(node is TypeSyntax)) continue;
                    var symInfo = model.GetSymbolInfo(node);
                    if (symInfo.Symbol == null || symInfo.Symbol is IErrorTypeSymbol)
                    {
                        string qname = NamespaceQualifiedName(node, model);
                        if (qname != null && IsDeniedNamespaceName(qname))
                            AddScan(findings, node.GetLocation(), "denied namespace", qname);
                        if (qname != null && DeniedTypes.Contains(qname))
                            AddScan(findings, node.GetLocation(), "denied type", qname);
                    }
                    CheckSym(symInfo.Symbol);
                    foreach (var cand in symInfo.CandidateSymbols) CheckSym(cand);
                    if (node is ExpressionSyntax)
                    {
                        var ti = model.GetTypeInfo(node);
                        CheckSym(ti.Type);
                        CheckSym(ti.ConvertedType);
                    }
                }
            }
            return findings.ToArray();
        }

        private static bool IsInUninstrumentedTypeMemberInit(SyntaxNode node)
        {
            for (SyntaxNode cur = node.Parent, child = node; cur != null; child = cur, cur = cur.Parent)
            {
                if (cur is BaseMethodDeclarationSyntax bm && (child == bm.Body || child == bm.ExpressionBody))
                    return false;
                if (cur is AccessorDeclarationSyntax acc && (child == acc.Body || child == acc.ExpressionBody))
                    return false;
                if (cur is PropertyDeclarationSyntax pd && child == pd.ExpressionBody)
                    return false;
                if (cur is IndexerDeclarationSyntax id && child == id.ExpressionBody)
                    return false;
                if (cur is LocalFunctionStatementSyntax lf && (child == lf.Body || child == lf.ExpressionBody))
                    return false;
                if (cur is AnonymousFunctionExpressionSyntax)
                    return false;
                if (cur is BaseFieldDeclarationSyntax bf && bf.Parent is TypeDeclarationSyntax)
                    return true;
                if (cur is ConstructorInitializerSyntax || cur is PrimaryConstructorBaseTypeSyntax)
                    return true;
                if (cur is TypeDeclarationSyntax)
                    return true;
            }
            return false;
        }

        private static void CheckReservedDeclaration(SyntaxNode node, ISet<string> findings)
        {
            string name = null;
            Location loc = null;
            if (node is VariableDeclaratorSyntax v) { name = v.Identifier.ValueText; loc = v.Identifier.GetLocation(); }
            else if (node is ParameterSyntax p) { name = p.Identifier.ValueText; loc = p.Identifier.GetLocation(); }
            else if (node is MethodDeclarationSyntax m) { name = m.Identifier.ValueText; loc = m.Identifier.GetLocation(); }
            else if (node is LocalFunctionStatementSyntax lf) { name = lf.Identifier.ValueText; loc = lf.Identifier.GetLocation(); }
            else if (node is BaseTypeDeclarationSyntax td) { name = td.Identifier.ValueText; loc = td.Identifier.GetLocation(); }
            else if (node is PropertyDeclarationSyntax pd) { name = pd.Identifier.ValueText; loc = pd.Identifier.GetLocation(); }
            else if (node is ForEachStatementSyntax fe) { name = fe.Identifier.ValueText; loc = fe.Identifier.GetLocation(); }
            else if (node is SingleVariableDesignationSyntax svd) { name = svd.Identifier.ValueText; loc = svd.Identifier.GetLocation(); }
            if (name != null && ReservedIdentifiers.Contains(name))
                AddScan(findings, loc, "reserved identifier", name);
        }

        private static void CheckSymbol(ISymbol symbol, Location loc, Compilation compilation, bool allowSyntheticBudget, ISet<string> findings)
        {
            if (symbol == null) return;
            if (symbol is IAliasSymbol alias) { CheckSymbol(alias.Target, loc, compilation, allowSyntheticBudget, findings); return; }
            if (symbol is IDynamicTypeSymbol) { AddScan(findings, loc, "dynamic", "dynamic"); return; }

            if (symbol is INamespaceSymbol nsSym)
            {
                string nsName = nsSym.ToDisplayString();
                if (IsDeniedNamespaceName(nsName))
                    AddScan(findings, loc, "denied namespace", nsName);
                return;
            }

            if (IsInDeniedNamespace(symbol.ContainingNamespace))
                AddScan(findings, loc, "denied namespace", symbol.ToDisplayString());

            string canon = Canonical(symbol);

            // Allow only synthetic MathBudget.{Tick,Enter,Exit} during post-rewrite rescan (M2).
            if (allowSyntheticBudget &&
                (canon == "LeafAutomation.ToolCheck.MathBudget" || SyntheticBudgetMembers.Contains(canon)))
            {
                return;
            }

            if (DeniedTypes.Contains(canon))
                AddScan(findings, loc, "denied type", canon);

            if (symbol is IMethodSymbol || symbol is IPropertySymbol || symbol is IEventSymbol || symbol is IFieldSymbol)
            {
                var member = symbol is IMethodSymbol rm && rm.ReducedFrom != null ? rm.ReducedFrom : symbol;
                string memberCanon = Canonical(member);
                if (DeniedMembers.Contains(memberCanon))
                    AddScan(findings, loc, "denied member", memberCanon);
            }

            var valueType = symbol is IMethodSymbol vm ? vm.ReturnType
                : symbol is IPropertySymbol vp ? vp.Type
                : symbol is IFieldSymbol vf ? vf.Type
                : symbol is ILocalSymbol vl ? vl.Type
                : symbol is IParameterSymbol vpar ? vpar.Type : null;
            if (valueType != null)
            {
                string vt = Canonical(valueType);
                if (vt == "System.Type" || DeniedTypes.Contains(vt) || IsInDeniedNamespace(valueType.ContainingNamespace))
                    AddScan(findings, loc, "denied type", vt);
            }

            if (!IsExempt(symbol, compilation))
            {
                bool allowed = true;
                if (symbol is INamedTypeSymbol nt)
                {
                    allowed = IsAllowedType(nt);
                }
                else if (symbol is IMethodSymbol || symbol is IPropertySymbol || symbol is IFieldSymbol || symbol is IEventSymbol)
                {
                    var member = symbol is IMethodSymbol rm && rm.ReducedFrom != null ? rm.ReducedFrom : symbol;
                    allowed = IsAllowedType(member.ContainingType) || AllowedMembers.Contains(Canonical(member));
                }
                if (!allowed) AddScan(findings, loc, "not allowlisted", canon);
            }

            if (symbol.ContainingType != null) CheckSymbol(symbol.ContainingType, loc, compilation, allowSyntheticBudget, findings);
            if (symbol is IArrayTypeSymbol arr) CheckSymbol(arr.ElementType, loc, compilation, allowSyntheticBudget, findings);
            if (symbol is IPointerTypeSymbol ptr) CheckSymbol(ptr.PointedAtType, loc, compilation, allowSyntheticBudget, findings);
            if (symbol is INamedTypeSymbol genType)
                foreach (var ta in genType.TypeArguments)
                    if (!(ta is ITypeParameterSymbol)) CheckSymbol(ta, loc, compilation, allowSyntheticBudget, findings);
            if (symbol is IMethodSymbol genMeth)
                foreach (var ta in genMeth.TypeArguments)
                    if (!(ta is ITypeParameterSymbol)) CheckSymbol(ta, loc, compilation, allowSyntheticBudget, findings);
        }

        private static bool IsAllowedType(INamedTypeSymbol type)
        {
            if (type == null) return false;
            string canon = Canonical(type);
            if (DeniedTypes.Contains(canon)) return false;
            if (AllowedTypes.Contains(canon)) return true;
            string ns = type.ContainingNamespace == null || type.ContainingNamespace.IsGlobalNamespace
                ? "" : type.ContainingNamespace.ToDisplayString();
            if (AllowedNamespaces.Contains(ns)) return true;
            if (canon == "System.Threading.CancellationToken") return false;
            return false;
        }

        private static bool IsExempt(ISymbol symbol, Compilation compilation) =>
            symbol.IsImplicitlyDeclared ||
            symbol.Locations.Any(l => l.IsInSource && compilation.ContainsSyntaxTree(l.SourceTree)) ||
            symbol is ITypeParameterSymbol || symbol is INamespaceSymbol || symbol is IErrorTypeSymbol ||
            symbol is ILocalSymbol || symbol is IParameterSymbol || symbol is IRangeVariableSymbol ||
            symbol is ILabelSymbol || symbol is IDiscardSymbol ||
            (symbol is INamedTypeSymbol nt && nt.IsAnonymousType) ||
            (symbol is IFieldSymbol fld && fld.ContainingType?.IsTupleType == true) ||
            (symbol is INamedTypeSymbol ct && Canonical(ct) == "System.Threading.CancellationToken");

        private static bool IsInDeniedNamespace(INamespaceSymbol ns)
        {
            for (; ns != null && !ns.IsGlobalNamespace; ns = ns.ContainingNamespace)
                if (DeniedNamespaces.Contains(ns.ToDisplayString())) return true;
            return false;
        }

        private static bool IsDeniedNamespaceName(string name)
        {
            for (;;)
            {
                if (DeniedNamespaces.Contains(name)) return true;
                int dot = name.LastIndexOf('.');
                if (dot < 0) return false;
                name = name.Substring(0, dot);
            }
        }

        private static string NamespaceQualifiedName(SyntaxNode node, SemanticModel model)
        {
            var symbol = model.GetSymbolInfo(node).Symbol;
            if (symbol is IAliasSymbol alias) symbol = alias.Target;
            if (symbol is INamespaceSymbol ns) return ns.ToDisplayString();
            if (symbol != null && !(symbol is IErrorTypeSymbol)) return null;
            if (node is AliasQualifiedNameSyntax aliasName) return aliasName.Name.Identifier.ValueText;
            SyntaxNode left;
            SimpleNameSyntax right;
            if (node is QualifiedNameSyntax q) { left = q.Left; right = q.Right; }
            else if (node is MemberAccessExpressionSyntax m) { left = m.Expression; right = m.Name; }
            else return null;
            string prefix = NamespaceQualifiedName(left, model);
            return prefix == null ? null : prefix + "." + right.Identifier.ValueText;
        }

        private static string Canonical(ISymbol symbol)
        {
            ISymbol def = symbol is IMethodSymbol m && m.ReducedFrom != null ? m.ReducedFrom : symbol;
            def = def.OriginalDefinition;
            if (def is INamedTypeSymbol t)
            {
                string prefix = t.ContainingType != null ? Canonical(t.ContainingType) + "."
                    : (t.ContainingNamespace == null || t.ContainingNamespace.IsGlobalNamespace ? "" : t.ContainingNamespace.ToDisplayString() + ".");
                return prefix + t.MetadataName;
            }
            if (def.ContainingType != null) return Canonical(def.ContainingType) + "." + def.Name;
            return def.ToDisplayString();
        }

        private static bool IsAnonymousType(Type t) =>
            t.IsGenericType
            && t.IsDefined(typeof(CompilerGeneratedAttribute), inherit: false)
            && t.Name.IndexOf("AnonymousType", StringComparison.Ordinal) >= 0;

        private static JToken SafeToJson(object value, Assembly scriptAssembly, int depth, ref int budget)
        {
            MathBudget.Tick();
            if (budget <= 0) return new JValue("[truncated]");
            budget--;
            if (value == null) return JValue.CreateNull();
            if (depth > 10) return new JValue("[max-depth]");
            if (value is bool b) return new JValue(b);
            if (value is int i) return new JValue(i);
            if (value is long l) return new JValue(l);
            if (value is short sh) return new JValue(sh);
            if (value is byte by) return new JValue(by);
            if (value is sbyte sb) return new JValue(sb);
            if (value is ushort us) return new JValue(us);
            if (value is uint ui) return new JValue(ui);
            if (value is ulong ul) return new JValue(ul);
            if (value is float f) return float.IsNaN(f) || float.IsInfinity(f) ? new JValue(f.ToString(CultureInfo.InvariantCulture)) : new JValue(Math.Round((double)f, 6));
            if (value is double d) return double.IsNaN(d) || double.IsInfinity(d) ? new JValue(d.ToString(CultureInfo.InvariantCulture)) : new JValue(Math.Round(d, 6));
            if (value is decimal dec) return new JValue(dec);
            if (value is string s) return new JValue(TruncateUtf8(s, 1500));
            if (value is char ch) return new JValue(ch.ToString());
            if (value is Enum en) return new JValue(en.ToString());
            if (value is StringBuilder strb) return new JValue(TruncateUtf8(strb.ToString(), 1500));
            if (value is MathGeom.Point2d p2) return new JArray(Math.Round(p2.X, 6), Math.Round(p2.Y, 6));
            if (value is MathGeom.Vector2d v2) return new JArray(Math.Round(v2.X, 6), Math.Round(v2.Y, 6));
            if (value is MathGeom.Point3d p3) return new JArray(Math.Round(p3.X, 6), Math.Round(p3.Y, 6), Math.Round(p3.Z, 6));
            if (value is MathGeom.Vector3d v3) return new JArray(Math.Round(v3.X, 6), Math.Round(v3.Y, 6), Math.Round(v3.Z, 6));
            // BF-2: Never reflect host/BCL objects (CancellationToken.WaitHandle, Delegate.Method, MathEvalContext, etc.).
            if (value is CancellationToken ct)
            {
                return new JObject { ["isCancellationRequested"] = ct.IsCancellationRequested };
            }
            if (value is Delegate || value is MathEvalContext || value is MathEvalGlobals || value is MathEvalLog)
            {
                return new JValue("[" + value.GetType().Name + "]");
            }
            // L6: Serialize Exception values explicitly without reflecting StackTrace or TargetSite.
            if (value is Exception ex)
            {
                return new JObject
                {
                    ["error"] = ex.GetType().Name,
                    ["message"] = TruncateUtf8(
                        string.Equals(ex.GetType().Namespace, "System", StringComparison.Ordinal) ? (ex.Message ?? "") : "(script exception)",
                        250)
                };
            }
            if (value is ITuple tuple)
            {
                var arr = new JArray();
                int len = Math.Min(tuple.Length, 32);
                for (int idx = 0; idx < len; idx++)
                {
                    MathBudget.Tick();
                    if (budget <= 0) { arr.Add("[truncated]"); break; }
                    arr.Add(SafeToJson(tuple[idx], scriptAssembly, depth + 1, ref budget));
                }
                return arr;
            }
            if (value is IDictionary dict)
            {
                var obj = new JObject();
                int count = 0;
                foreach (DictionaryEntry entry in dict)
                {
                    MathBudget.Tick();
                    if (++count > 200 || budget <= 0) { obj["_truncated"] = true; break; }
                    string key = TruncateUtf8(Convert.ToString(entry.Key, CultureInfo.InvariantCulture) ?? "", 100);
                    obj[key] = SafeToJson(entry.Value, scriptAssembly, depth + 1, ref budget);
                }
                return obj;
            }
            if (value is IEnumerable seq)
            {
                var arr = new JArray();
                int count = 0;
                foreach (object item in seq)
                {
                    MathBudget.Tick();
                    if (++count > 200 || budget <= 0) { arr.Add("[truncated]"); break; }
                    arr.Add(SafeToJson(item, scriptAssembly, depth + 1, ref budget));
                }
                return arr;
            }
            var t = value.GetType();
            if (t.IsGenericType && t.GetGenericTypeDefinition() == typeof(KeyValuePair<,>))
            {
                var kp = t.GetProperty("Key");
                var vp = t.GetProperty("Value");
                return new JObject
                {
                    ["key"] = SafeToJson(kp?.GetValue(value), scriptAssembly, depth + 1, ref budget),
                    ["value"] = SafeToJson(vp?.GetValue(value), scriptAssembly, depth + 1, ref budget)
                };
            }
            // BF-2: Reflect public instance properties ONLY on script-declared or compiler-generated anonymous types.
            if (t.Assembly == scriptAssembly || IsAnonymousType(t))
            {
                var obj = new JObject();
                var seen = new HashSet<string>(StringComparer.Ordinal);
                int count = 0;
                for (var cur = t; cur != null && (cur.Assembly == scriptAssembly || IsAnonymousType(cur)); cur = cur.BaseType)
                {
                    var props = cur.GetProperties(BindingFlags.Public | BindingFlags.Instance | BindingFlags.DeclaredOnly);
                    foreach (var p in props)
                    {
                        MathBudget.Tick();
                        if (p.GetIndexParameters().Length != 0 || !p.CanRead || !seen.Add(p.Name)) continue;
                        if (++count > 64 || budget <= 0) { obj["_truncated"] = true; return obj; }
                        object pv;
                        try { pv = p.GetValue(value); }
                        catch (TargetInvocationException tie) when (tie.InnerException is OperationCanceledException) { throw tie.InnerException; }
                        catch (TargetInvocationException tie) when (tie.InnerException is InsufficientExecutionStackException) { throw tie.InnerException; }
                        catch (OperationCanceledException) { throw; }
                        catch (InsufficientExecutionStackException) { throw; }
                        catch { pv = "[unreadable]"; }
                        obj[p.Name] = SafeToJson(pv, scriptAssembly, depth + 1, ref budget);
                    }
                }
                return obj;
            }
            // BF-2: All other non-script BCL/host types serialize as opaque type labels (never invoking ToString or reflecting properties).
            return new JValue("[" + t.Name + "]");
        }

        private static string FormatDiag(Diagnostic d)
        {
            var span = d.Location.GetLineSpan();
            string path = string.IsNullOrEmpty(span.Path) ? "main.csx" : span.Path;
            return $"{path}({span.StartLinePosition.Line + 1},{span.StartLinePosition.Character + 1}): {d.Id}: {d.GetMessage()}";
        }

        private static void AddScan(ISet<string> findings, Location loc, string rule, string detail)
        {
            var span = loc.GetLineSpan();
            string path = string.IsNullOrEmpty(span.Path) ? "main.csx" : span.Path;
            findings.Add($"{path}({span.StartLinePosition.Line + 1},{span.StartLinePosition.Character + 1}): scan: {rule}: {detail}");
        }

        private static int EmitFail(TextWriter stdout, string decision, IEnumerable<string> diagnostics, Stopwatch sw)
        {
            // M4: Enforce strict UTF-8 byte ceiling (<= 7 KiB for failure responses).
            var diagArr = new JArray();
            int usedBytes = 256;
            foreach (string raw in diagnostics.Take(20))
            {
                string item = TruncateUtf8(raw ?? "", 300);
                int itemBytes = Encoding.UTF8.GetByteCount(item) + 16;
                if (usedBytes + itemBytes > MaxFailStdoutBytes) break;
                diagArr.Add(item);
                usedBytes += itemBytes;
            }
            var obj = new JObject
            {
                ["schema"] = "leaf.eval-math.v1",
                ["ok"] = false,
                ["decision"] = decision,
                ["diagnostics"] = diagArr,
                ["ms"] = (int)sw.ElapsedMilliseconds
            };
            string json = obj.ToString(Formatting.None);
            if (Encoding.UTF8.GetByteCount(json) > MaxFailStdoutBytes - 2)
            {
                obj["diagnostics"] = new JArray(diagArr.Count > 0 ? TruncateUtf8(diagArr[0].Value<string>() ?? "", 512) : decision);
                json = obj.ToString(Formatting.None);
            }
            stdout.WriteLine(json);
            return 1;
        }

        private static string TruncateUtf8(string s, int maxBytes)
        {
            if (string.IsNullOrEmpty(s) || maxBytes <= 0) return "";
            if (Encoding.UTF8.GetByteCount(s) <= maxBytes) return s;
            int bytes = 0;
            int len = 0;
            while (len < s.Length)
            {
                int charLen = char.IsHighSurrogate(s[len]) && len + 1 < s.Length && char.IsLowSurrogate(s[len + 1]) ? 2 : 1;
                int b = Encoding.UTF8.GetByteCount(s, len, charLen);
                if (bytes + b > maxBytes) break;
                bytes += b;
                len += charLen;
            }
            return s.Substring(0, len);
        }

        private sealed class CollectibleMathLoadContext : AssemblyLoadContext
        {
            public CollectibleMathLoadContext() : base(isCollectible: true) { }
            protected override Assembly Load(AssemblyName assemblyName) => null;
        }

        private sealed class MathBudgetRewriter : CSharpSyntaxRewriter
        {
            private readonly SemanticModel semanticModel;
            private static readonly StatementSyntax TickStmt =
                SyntaxFactory.ParseStatement("global::LeafAutomation.ToolCheck.MathBudget.Tick();\n");
            private static readonly StatementSyntax EnterStmt =
                SyntaxFactory.ParseStatement("global::LeafAutomation.ToolCheck.MathBudget.Enter();\n");
            private static readonly StatementSyntax ExitStmt =
                SyntaxFactory.ParseStatement("global::LeafAutomation.ToolCheck.MathBudget.Exit();\n");

            public MathBudgetRewriter(SemanticModel model)
            {
                semanticModel = model;
            }

            private static BlockSyntax InjectTick(StatementSyntax body)
            {
                if (body is BlockSyntax block)
                    return block.WithStatements(block.Statements.Insert(0, TickStmt));
                var safeBody = body.WithTrailingTrivia(body.GetTrailingTrivia().Add(SyntaxFactory.LineFeed));
                return SyntaxFactory.Block(TickStmt, safeBody);
            }

            private static BlockSyntax WrapCallable(BlockSyntax body)
            {
                // N2: Ensure trailing newline before finally so a trailing // comment on body cannot swallow finally.
                var safeBody = body.WithTrailingTrivia(body.GetTrailingTrivia().Add(SyntaxFactory.LineFeed));
                var tryStmt = SyntaxFactory.TryStatement(
                    safeBody,
                    default,
                    SyntaxFactory.FinallyClause(SyntaxFactory.Block(ExitStmt)));
                return SyntaxFactory.Block(EnterStmt, tryStmt).WithTrailingTrivia(SyntaxFactory.LineFeed);
            }

            private static BlockSyntax ExpressionToBlock(ExpressionSyntax rawExpr, bool isVoid)
            {
                var expr = rawExpr.WithoutLeadingTrivia();
                StatementSyntax bodyStmt;
                // N2: Handle expression-bodied throw (=> throw ...) as ThrowStatement rather than return throw.
                if (expr is ThrowExpressionSyntax te)
                {
                    var thrown = te.Expression.WithTrailingTrivia(te.Expression.GetTrailingTrivia().Add(SyntaxFactory.LineFeed));
                    bodyStmt = SyntaxFactory.ThrowStatement(
                        SyntaxFactory.Token(SyntaxKind.ThrowKeyword).WithTrailingTrivia(SyntaxFactory.Space),
                        thrown,
                        SyntaxFactory.Token(SyntaxKind.SemicolonToken))
                        .WithTrailingTrivia(SyntaxFactory.LineFeed);
                }
                else
                {
                    var safeExpr = expr.WithTrailingTrivia(expr.GetTrailingTrivia().Add(SyntaxFactory.LineFeed));
                    bodyStmt = isVoid
                        ? (StatementSyntax)SyntaxFactory.ExpressionStatement(safeExpr, SyntaxFactory.Token(SyntaxKind.SemicolonToken))
                            .WithTrailingTrivia(SyntaxFactory.LineFeed)
                        : SyntaxFactory.ReturnStatement(
                            SyntaxFactory.Token(SyntaxKind.ReturnKeyword).WithTrailingTrivia(SyntaxFactory.Space),
                            safeExpr,
                            SyntaxFactory.Token(SyntaxKind.SemicolonToken))
                            .WithTrailingTrivia(SyntaxFactory.LineFeed);
                }
                return WrapCallable(SyntaxFactory.Block(bodyStmt));
            }

            private static bool IsVoidType(TypeSyntax returnType) =>
                returnType is PredefinedTypeSyntax pt && pt.Keyword.IsKind(SyntaxKind.VoidKeyword);

            public override SyntaxNode VisitForStatement(ForStatementSyntax node)
            {
                var visited = (ForStatementSyntax)base.VisitForStatement(node);
                return visited.WithStatement(InjectTick(visited.Statement));
            }

            public override SyntaxNode VisitForEachStatement(ForEachStatementSyntax node)
            {
                var visited = (ForEachStatementSyntax)base.VisitForEachStatement(node);
                return visited.WithStatement(InjectTick(visited.Statement));
            }

            public override SyntaxNode VisitForEachVariableStatement(ForEachVariableStatementSyntax node)
            {
                var visited = (ForEachVariableStatementSyntax)base.VisitForEachVariableStatement(node);
                return visited.WithStatement(InjectTick(visited.Statement));
            }

            public override SyntaxNode VisitWhileStatement(WhileStatementSyntax node)
            {
                var visited = (WhileStatementSyntax)base.VisitWhileStatement(node);
                return visited.WithStatement(InjectTick(visited.Statement));
            }

            public override SyntaxNode VisitDoStatement(DoStatementSyntax node)
            {
                var visited = (DoStatementSyntax)base.VisitDoStatement(node);
                return visited.WithStatement(InjectTick(visited.Statement));
            }

            public override SyntaxNode VisitMethodDeclaration(MethodDeclarationSyntax node)
            {
                var visited = (MethodDeclarationSyntax)base.VisitMethodDeclaration(node);
                if (visited.Body != null) return visited.WithBody(WrapCallable(visited.Body));
                if (visited.ExpressionBody != null)
                {
                    return visited.WithExpressionBody(null).WithSemicolonToken(default)
                        .WithBody(ExpressionToBlock(visited.ExpressionBody.Expression, IsVoidType(visited.ReturnType)));
                }
                return visited;
            }

            public override SyntaxNode VisitLocalFunctionStatement(LocalFunctionStatementSyntax node)
            {
                var visited = (LocalFunctionStatementSyntax)base.VisitLocalFunctionStatement(node);
                if (visited.Body != null) return visited.WithBody(WrapCallable(visited.Body));
                if (visited.ExpressionBody != null)
                {
                    return visited.WithExpressionBody(null).WithSemicolonToken(default)
                        .WithBody(ExpressionToBlock(visited.ExpressionBody.Expression, IsVoidType(visited.ReturnType)));
                }
                return visited;
            }

            public override SyntaxNode VisitConstructorDeclaration(ConstructorDeclarationSyntax node)
            {
                var visited = (ConstructorDeclarationSyntax)base.VisitConstructorDeclaration(node);
                if (visited.Body != null) return visited.WithBody(WrapCallable(visited.Body));
                if (visited.ExpressionBody != null)
                {
                    return visited.WithExpressionBody(null).WithSemicolonToken(default)
                        .WithBody(ExpressionToBlock(visited.ExpressionBody.Expression, isVoid: true));
                }
                return visited;
            }

            public override SyntaxNode VisitOperatorDeclaration(OperatorDeclarationSyntax node)
            {
                var visited = (OperatorDeclarationSyntax)base.VisitOperatorDeclaration(node);
                if (visited.Body != null) return visited.WithBody(WrapCallable(visited.Body));
                if (visited.ExpressionBody != null)
                {
                    return visited.WithExpressionBody(null).WithSemicolonToken(default)
                        .WithBody(ExpressionToBlock(visited.ExpressionBody.Expression, isVoid: false));
                }
                return visited;
            }

            public override SyntaxNode VisitConversionOperatorDeclaration(ConversionOperatorDeclarationSyntax node)
            {
                var visited = (ConversionOperatorDeclarationSyntax)base.VisitConversionOperatorDeclaration(node);
                if (visited.Body != null) return visited.WithBody(WrapCallable(visited.Body));
                if (visited.ExpressionBody != null)
                {
                    return visited.WithExpressionBody(null).WithSemicolonToken(default)
                        .WithBody(ExpressionToBlock(visited.ExpressionBody.Expression, isVoid: false));
                }
                return visited;
            }

            public override SyntaxNode VisitAccessorDeclaration(AccessorDeclarationSyntax node)
            {
                var visited = (AccessorDeclarationSyntax)base.VisitAccessorDeclaration(node);
                if (visited.Body != null) return visited.WithBody(WrapCallable(visited.Body));
                if (visited.ExpressionBody != null)
                {
                    bool isVoid = !visited.IsKind(SyntaxKind.GetAccessorDeclaration);
                    return visited.WithExpressionBody(null).WithSemicolonToken(default)
                        .WithBody(ExpressionToBlock(visited.ExpressionBody.Expression, isVoid));
                }
                return visited;
            }

            public override SyntaxNode VisitPropertyDeclaration(PropertyDeclarationSyntax node)
            {
                var visited = (PropertyDeclarationSyntax)base.VisitPropertyDeclaration(node);
                if (visited.ExpressionBody != null)
                {
                    var getAccessor = SyntaxFactory.AccessorDeclaration(
                        SyntaxKind.GetAccessorDeclaration,
                        ExpressionToBlock(visited.ExpressionBody.Expression, isVoid: false));
                    return visited.WithExpressionBody(null).WithSemicolonToken(default)
                        .WithAccessorList(SyntaxFactory.AccessorList(SyntaxFactory.SingletonList(getAccessor)));
                }
                return visited;
            }

            public override SyntaxNode VisitIndexerDeclaration(IndexerDeclarationSyntax node)
            {
                var visited = (IndexerDeclarationSyntax)base.VisitIndexerDeclaration(node);
                if (visited.ExpressionBody != null)
                {
                    var getAccessor = SyntaxFactory.AccessorDeclaration(
                        SyntaxKind.GetAccessorDeclaration,
                        ExpressionToBlock(visited.ExpressionBody.Expression, isVoid: false));
                    return visited.WithExpressionBody(null).WithSemicolonToken(default)
                        .WithAccessorList(SyntaxFactory.AccessorList(SyntaxFactory.SingletonList(getAccessor)));
                }
                return visited;
            }

            public override SyntaxNode VisitSimpleLambdaExpression(SimpleLambdaExpressionSyntax node)
            {
                bool isVoid = (semanticModel.GetSymbolInfo(node).Symbol as IMethodSymbol)?.ReturnsVoid ?? false;
                var visited = (SimpleLambdaExpressionSyntax)base.VisitSimpleLambdaExpression(node);
                if (visited.Block != null) return visited.WithBlock(WrapCallable(visited.Block));
                if (visited.ExpressionBody != null)
                {
                    return visited.WithExpressionBody(null)
                        .WithBlock(ExpressionToBlock(visited.ExpressionBody, isVoid));
                }
                return visited;
            }

            public override SyntaxNode VisitParenthesizedLambdaExpression(ParenthesizedLambdaExpressionSyntax node)
            {
                bool isVoid = (semanticModel.GetSymbolInfo(node).Symbol as IMethodSymbol)?.ReturnsVoid ?? false;
                var visited = (ParenthesizedLambdaExpressionSyntax)base.VisitParenthesizedLambdaExpression(node);
                if (visited.Block != null) return visited.WithBlock(WrapCallable(visited.Block));
                if (visited.ExpressionBody != null)
                {
                    return visited.WithExpressionBody(null)
                        .WithBlock(ExpressionToBlock(visited.ExpressionBody, isVoid));
                }
                return visited;
            }

            public override SyntaxNode VisitAnonymousMethodExpression(AnonymousMethodExpressionSyntax node)
            {
                var visited = (AnonymousMethodExpressionSyntax)base.VisitAnonymousMethodExpression(node);
                if (visited.Block != null) return visited.WithBlock(WrapCallable(visited.Block));
                return visited;
            }
        }

        // Trusted host-free pure-math subset of lib/leaf-std.csx v3.
        private const string LeafMathStdCsx = @"
using System;
using System.Collections.Generic;
using LeafAutomation.ToolCheck.MathGeom;

bool Leaf_Finite(double value)
{
    return !double.IsNaN(value) && !double.IsInfinity(value);
}

List<Point2d> Leaf_Grid(double x, double y, int rows, int cols, double dx, double dy)
{
    var pts = new List<Point2d>();
    for (int r = 0; r < rows; r++)
        for (int c = 0; c < cols; c++)
            pts.Add(new Point2d(x + c * dx, y + r * dy));
    return pts;
}

bool Leaf_PointOnSeg(double px, double py, double ax, double ay, double bx, double by, double eps)
{
    double dx = bx - ax, dy = by - ay;
    double lenSq = dx * dx + dy * dy;
    if (lenSq <= eps * eps)
        return Math.Abs(px - ax) <= eps && Math.Abs(py - ay) <= eps;
    double t = ((px - ax) * dx + (py - ay) * dy) / lenSq;
    if (t < -eps || t > 1.0 + eps) return false;
    t = Math.Max(0.0, Math.Min(1.0, t));
    double cx = ax + t * dx, cy = ay + t * dy;
    double ex = px - cx, ey = py - cy;
    return ex * ex + ey * ey <= eps * eps;
}

bool Leaf_PointInPoly(IList<Point2d> ring, double x, double y)
{
    if (ring == null || ring.Count < 3 || !Leaf_Finite(x) || !Leaf_Finite(y)) return false;
    int n = ring.Count;
    bool inside = false;
    for (int i = 0, j = n - 1; i < n; j = i++)
    {
        double xi = ring[i].X, yi = ring[i].Y;
        double xj = ring[j].X, yj = ring[j].Y;
        if (Leaf_PointOnSeg(x, y, xj, yj, xi, yi, 1e-9)) return true;
        if ((yi > y) != (yj > y) && x < (xj - xi) * (y - yi) / (yj - yi) + xi)
            inside = !inside;
    }
    return inside;
}

bool Leaf_SegHitsOpenRect(double ax, double ay, double bx, double by, double rx0, double ry0, double rx1, double ry1)
{
    double dx = bx - ax, dy = by - ay;
    double t0 = 0.0, t1 = 1.0;
    double[] p = new double[] { -dx, dx, -dy, dy };
    double[] q = new double[] { ax - rx0, rx1 - ax, ay - ry0, ry1 - ay };
    for (int k = 0; k < 4; k++)
    {
        if (Math.Abs(p[k]) <= 1e-15) { if (q[k] < 0) return false; }
        else
        {
            double r = q[k] / p[k];
            if (p[k] < 0) { if (r > t1) return false; if (r > t0) t0 = r; }
            else { if (r < t0) return false; if (r < t1) t1 = r; }
        }
    }
    return t0 <= t1;
}

bool Leaf_RectInPoly(IList<Point2d> ring, double x, double y, double w, double h)
{
    if (ring == null || ring.Count < 3 || !Leaf_Finite(x) || !Leaf_Finite(y)
        || !Leaf_Finite(w) || !Leaf_Finite(h) || w <= 0 || h <= 0)
        return false;
    double x1 = x + w, y1 = y + h;
    double cx = x + w * 0.5, cy = y + h * 0.5;
    if (!Leaf_PointInPoly(ring, x, y) || !Leaf_PointInPoly(ring, x1, y)
        || !Leaf_PointInPoly(ring, x1, y1) || !Leaf_PointInPoly(ring, x, y1)
        || !Leaf_PointInPoly(ring, cx, cy))
        return false;
    double epsX = Math.Min(w * 0.25, 1e-7 * Math.Max(1.0, w));
    double epsY = Math.Min(h * 0.25, 1e-7 * Math.Max(1.0, h));
    double epsCenter = Math.Min(epsX, epsY);
    double ix0 = x + epsX, iy0 = y + epsY, ix1 = x1 - epsX, iy1 = y1 - epsY;
    int n = ring.Count;
    for (int i = 0, j = n - 1; i < n; j = i++)
    {
        double ax = ring[j].X, ay = ring[j].Y, bx = ring[i].X, by = ring[i].Y;
        if (Leaf_PointOnSeg(cx, cy, ax, ay, bx, by, epsCenter)) return false;
        if (ix0 < ix1 && iy0 < iy1 && Leaf_SegHitsOpenRect(ax, ay, bx, by, ix0, iy0, ix1, iy1))
            return false;
    }
    return true;
}

void Leaf_HeapSort2Key(int[] idx, double[] k1, double[] k2)
{
    int n = idx.Length;
    for (int start = (n - 2) / 2; start >= 0; start--)
    {
        int root = start;
        while (root * 2 + 1 < n)
        {
            int child = root * 2 + 1;
            int swap = root;
            int ia = idx[swap], ib = idx[child];
            if (k1[ia] < k1[ib] || (k1[ia] == k1[ib] && (k2[ia] < k2[ib] || (k2[ia] == k2[ib] && ia < ib)))) swap = child;
            if (child + 1 < n)
            {
                int ic = idx[child + 1], isw = idx[swap];
                if (k1[isw] < k1[ic] || (k1[isw] == k1[ic] && (k2[isw] < k2[ic] || (k2[isw] == k2[ic] && isw < ic)))) swap = child + 1;
            }
            if (swap == root) break;
            int t = idx[root]; idx[root] = idx[swap]; idx[swap] = t;
            root = swap;
        }
    }
    for (int end = n - 1; end > 0; end--)
    {
        int t = idx[end]; idx[end] = idx[0]; idx[0] = t;
        int root = 0;
        while (root * 2 + 1 < end)
        {
            int child = root * 2 + 1;
            int swap = root;
            int ia = idx[swap], ib = idx[child];
            if (k1[ia] < k1[ib] || (k1[ia] == k1[ib] && (k2[ia] < k2[ib] || (k2[ia] == k2[ib] && ia < ib)))) swap = child;
            if (child + 1 < end)
            {
                int ic = idx[child + 1], isw = idx[swap];
                if (k1[isw] < k1[ic] || (k1[isw] == k1[ic] && (k2[isw] < k2[ic] || (k2[isw] == k2[ic] && isw < ic)))) swap = child + 1;
            }
            if (swap == root) break;
            int tmp = idx[root]; idx[root] = idx[swap]; idx[swap] = tmp;
            root = swap;
        }
    }
}

List<Point2d> Leaf_ConvexHull(IList<Point2d> pts)
{
    var empty = new List<Point2d>();
    if (pts == null || pts.Count == 0) return empty;
    var fx = new List<double>();
    var fy = new List<double>();
    for (int i = 0; i < pts.Count; i++)
    {
        double px = pts[i].X, py = pts[i].Y;
        if (Leaf_Finite(px) && Leaf_Finite(py)) { fx.Add(px); fy.Add(py); }
    }
    int n = fx.Count;
    if (n == 0) return empty;
    var xs = fx.ToArray();
    var ys = fy.ToArray();
    var order = new int[n];
    for (int i = 0; i < n; i++) order[i] = i;
    if (n > 1) Leaf_HeapSort2Key(order, xs, ys);
    var ux = new List<double>();
    var uy = new List<double>();
    for (int i = 0; i < n; i++)
    {
        double px = xs[order[i]], py = ys[order[i]];
        if (ux.Count > 0 && Math.Abs(px - ux[ux.Count - 1]) <= 1e-12 && Math.Abs(py - uy[uy.Count - 1]) <= 1e-12) continue;
        ux.Add(px); uy.Add(py);
    }
    int m = ux.Count;
    if (m <= 2) { var small = new List<Point2d>(); for (int i = 0; i < m; i++) small.Add(new Point2d(ux[i], uy[i])); return small; }
    var hx = new double[2 * m];
    var hy = new double[2 * m];
    int k = 0;
    for (int i = 0; i < m; i++)
    {
        while (k >= 2 && (hx[k - 1] - hx[k - 2]) * (uy[i] - hy[k - 2]) - (hy[k - 1] - hy[k - 2]) * (ux[i] - hx[k - 2]) <= 1e-12) k--;
        hx[k] = ux[i]; hy[k] = uy[i]; k++;
    }
    int lower = k + 1;
    for (int i = m - 2; i >= 0; i--)
    {
        while (k >= lower && (hx[k - 1] - hx[k - 2]) * (uy[i] - hy[k - 2]) - (hy[k - 1] - hy[k - 2]) * (ux[i] - hx[k - 2]) <= 1e-12) k--;
        hx[k] = ux[i]; hy[k] = uy[i]; k++;
    }
    var hull = new List<Point2d>(k - 1);
    for (int i = 0; i < k - 1; i++) hull.Add(new Point2d(hx[i], hy[i]));
    return hull;
}

List<Point2d> Leaf_ClipHalfPlane(IList<Point2d> poly, Point2d pt, Vector2d inwardNormal)
{
    var res = new List<Point2d>();
    if (poly == null || poly.Count == 0) return res;
    double nlen = Math.Sqrt(inwardNormal.X * inwardNormal.X + inwardNormal.Y * inwardNormal.Y);
    if (!Leaf_Finite(nlen) || nlen <= 1e-12) { for (int i = 0; i < poly.Count; i++) res.Add(poly[i]); return res; }
    double nx = inwardNormal.X / nlen, ny = inwardNormal.Y / nlen;
    int n = poly.Count;
    double eps = 1e-10;
    for (int i = 0; i < n; i++)
    {
        Point2d a = poly[i], b = poly[(i + 1) % n];
        double da = (a.X - pt.X) * nx + (a.Y - pt.Y) * ny;
        double db = (b.X - pt.X) * nx + (b.Y - pt.Y) * ny;
        bool inA = da >= -eps, inB = db >= -eps;
        if (inA && inB) res.Add(b);
        else if (inA && !inB) { double d = da - db; if (Math.Abs(d) > 1e-15) { double t = da / d; res.Add(new Point2d(a.X + t * (b.X - a.X), a.Y + t * (b.Y - a.Y))); } }
        else if (!inA && inB) { double d = da - db; if (Math.Abs(d) > 1e-15) { double t = da / d; res.Add(new Point2d(a.X + t * (b.X - a.X), a.Y + t * (b.Y - a.Y))); } res.Add(b); }
    }
    var clean = new List<Point2d>(res.Count);
    for (int i = 0; i < res.Count; i++)
    {
        Point2d p = res[i];
        if (clean.Count > 0 && Math.Abs(p.X - clean[clean.Count - 1].X) <= 1e-9 && Math.Abs(p.Y - clean[clean.Count - 1].Y) <= 1e-9) continue;
        clean.Add(p);
    }
    if (clean.Count > 1 && Math.Abs(clean[0].X - clean[clean.Count - 1].X) <= 1e-9 && Math.Abs(clean[0].Y - clean[clean.Count - 1].Y) <= 1e-9)
        clean.RemoveAt(clean.Count - 1);
    return clean.Count >= 3 ? clean : new List<Point2d>();
}

List<Point2d> Leaf_OffsetConvex(IList<Point2d> hull, double margin, double miterLimit = 3.0)
{
    if (hull == null || hull.Count < 3 || !Leaf_Finite(margin)) return new List<Point2d>();
    int n = hull.Count;
    var ring = new List<Point2d>(n);
    for (int i = 0; i < n; i++) ring.Add(hull[i]);
    double twiceArea = 0;
    for (int i = 0; i < n; i++) { Point2d a = ring[i], b = ring[(i + 1) % n]; twiceArea += a.X * b.Y - b.X * a.Y; }
    if (twiceArea < 0) ring.Reverse();
    if (Math.Abs(margin) <= 1e-12) return ring;
    if (margin < 0)
    {
        double inset = -margin;
        List<Point2d> cur = ring;
        for (int i = 0; i < n && cur.Count >= 3; i++)
        {
            Point2d a = ring[i], b = ring[(i + 1) % n];
            double dx = b.X - a.X, dy = b.Y - a.Y;
            double len = Math.Sqrt(dx * dx + dy * dy);
            if (len <= 1e-12) continue;
            double inx = -dy / len, iny = dx / len;
            cur = Leaf_ClipHalfPlane(cur, new Point2d(a.X + inset * inx, a.Y + inset * iny), new Vector2d(inx, iny));
        }
        return cur;
    }
    double limit = Leaf_Finite(miterLimit) && miterLimit >= 1.0 ? miterLimit : 3.0;
    double maxDist = limit * margin;
    var onx = new double[n]; var ony = new double[n]; var oc = new double[n];
    for (int i = 0; i < n; i++)
    {
        Point2d a = ring[i], b = ring[(i + 1) % n];
        double dx = b.X - a.X, dy = b.Y - a.Y;
        double len = Math.Sqrt(dx * dx + dy * dy);
        if (len <= 1e-12) return new List<Point2d>();
        onx[i] = dy / len; ony[i] = -dx / len;
        oc[i] = onx[i] * a.X + ony[i] * a.Y + margin;
    }
    var outPts = new List<Point2d>(n * 2);
    for (int i = 0; i < n; i++)
    {
        int prev = (i + n - 1) % n;
        double vx = ring[i].X, vy = ring[i].Y;
        double det = onx[prev] * ony[i] - onx[i] * ony[prev];
        bool bevel = false; double ix = 0, iy = 0;
        if (Math.Abs(det) > 1e-12)
        {
            ix = (oc[prev] * ony[i] - oc[i] * ony[prev]) / det;
            iy = (onx[prev] * oc[i] - onx[i] * oc[prev]) / det;
            double dist = Math.Sqrt((ix - vx) * (ix - vx) + (iy - vy) * (iy - vy));
            if (!Leaf_Finite(dist) || dist > maxDist) bevel = true;
        }
        else bevel = true;
        if (!bevel) outPts.Add(new Point2d(ix, iy));
        else
        {
            double bx = onx[prev] + onx[i], by = ony[prev] + ony[i];
            double blen = Math.Sqrt(bx * bx + by * by);
            if (blen > 1e-12)
            {
                bx /= blen; by /= blen;
                double bc = bx * vx + by * vy + maxDist;
                double d1 = onx[prev] * by - bx * ony[prev];
                double d2 = bx * ony[i] - onx[i] * by;
                outPts.Add(Math.Abs(d1) > 1e-12 ? new Point2d((oc[prev] * by - bc * ony[prev]) / d1, (onx[prev] * bc - bx * oc[prev]) / d1) : new Point2d(vx + margin * onx[prev], vy + margin * ony[prev]));
                outPts.Add(Math.Abs(d2) > 1e-12 ? new Point2d((bc * ony[i] - oc[i] * by) / d2, (bx * oc[i] - onx[i] * bc) / d2) : new Point2d(vx + margin * onx[i], vy + margin * ony[i]));
            }
            else { outPts.Add(new Point2d(vx + margin * onx[prev], vy + margin * ony[prev])); outPts.Add(new Point2d(vx + margin * onx[i], vy + margin * ony[i])); }
        }
    }
    return outPts;
}

List<double[]> Leaf_SamplePath(IList<Point2d> pts, bool closed, int count)
{
    var samples = new List<double[]>();
    if (pts == null || pts.Count == 0 || count <= 0) return samples;
    if (count > 100000) throw new ArgumentException(""sample count exceeds 100000"");
    if (pts.Count == 1) { for (int i = 0; i < count; i++) samples.Add(new double[] { pts[0].X, pts[0].Y, 0.0 }); return samples; }
    int segCount = closed ? pts.Count : pts.Count - 1;
    var cum = new double[segCount + 1];
    for (int i = 0; i < segCount; i++) { Point2d a = pts[i], b = pts[(i + 1) % pts.Count]; double dx = b.X - a.X, dy = b.Y - a.Y; cum[i + 1] = cum[i] + Math.Sqrt(dx * dx + dy * dy); }
    double total = cum[segCount];
    if (!Leaf_Finite(total) || total <= 1e-12) { for (int i = 0; i < count; i++) samples.Add(new double[] { pts[0].X, pts[0].Y, 0.0 }); return samples; }
    int seg = 0;
    for (int k = 0; k < count; k++)
    {
        double s = closed ? total * k / count : (count == 1 ? total * 0.5 : total * k / (count - 1));
        while (seg + 1 < segCount && cum[seg + 1] < s) seg++;
        Point2d a = pts[seg], b = pts[(seg + 1) % pts.Count];
        double segLen = cum[seg + 1] - cum[seg];
        double t = segLen > 1e-12 ? Math.Max(0.0, Math.Min(1.0, (s - cum[seg]) / segLen)) : 0.0;
        double dx = b.X - a.X, dy = b.Y - a.Y;
        samples.Add(new double[] { a.X + t * dx, a.Y + t * dy, (dx == 0 && dy == 0) ? 0.0 : Math.Atan2(dy, dx) });
    }
    return samples;
}

List<int> Leaf_AllocateCounts(IList<double> weights, int total)
{
    var counts = new List<int>();
    if (weights == null || weights.Count == 0) return counts;
    int n = weights.Count;
    for (int i = 0; i < n; i++) counts.Add(0);
    if (total <= 0) return counts;
    var w = new double[n]; double sumW = 0.0;
    for (int i = 0; i < n; i++) if (Leaf_Finite(weights[i]) && weights[i] > 0) { w[i] = weights[i]; sumW += w[i]; }
    if (!Leaf_Finite(sumW) || sumW <= 1e-15) { int b = total / n, r = total % n; for (int i = 0; i < n; i++) counts[i] = b + (i < r ? 1 : 0); return counts; }
    var rem = new double[n]; var used = new bool[n]; int assigned = 0;
    for (int i = 0; i < n; i++) { double ex = w[i] * total / sumW; int fl = (int)Math.Floor(ex); counts[i] = fl; rem[i] = ex - fl; assigned += fl; }
    int left = total - assigned;
    while (left > 0)
    {
        Ctx.Cancel.ThrowIfCancellationRequested();
        int best = -1; double bestRem = -1.0;
        for (int i = 0; i < n; i++) if (!used[i] && rem[i] > bestRem) { bestRem = rem[i]; best = i; }
        if (best < 0) { for (int i = 0; i < n; i++) used[i] = false; continue; }
        used[best] = true; counts[best]++; left--;
    }
    return counts;
}

List<double[]> Leaf_ShelfPack(IList<double[]> sizes, int cols, double pad, double colGap, double rowGap)
{
    var boxes = new List<double[]>();
    if (sizes == null || sizes.Count == 0) return boxes;
    int n = sizes.Count;
    int nCols = cols < 1 ? 1 : cols;
    int nRows = (n + nCols - 1) / nCols;
    double p = Leaf_Finite(pad) && pad >= 0 ? pad : 0.0;
    double cg = Leaf_Finite(colGap) && colGap > 0 ? colGap : (p > 0 ? p : 1e-3);
    double rg = Leaf_Finite(rowGap) && rowGap > 0 ? rowGap : (p > 0 ? p : 1e-3);
    var colW = new double[nCols]; var rowH = new double[nRows];
    for (int i = 0; i < n; i++)
    {
        int r = i / nCols, c = i % nCols;
        double[] sz = sizes[i];
        double iw = (sz != null && sz.Length >= 1 && Leaf_Finite(sz[0]) && sz[0] > 0) ? sz[0] : 1.0;
        double ih = (sz != null && sz.Length >= 2 && Leaf_Finite(sz[1]) && sz[1] > 0) ? sz[1] : 1.0;
        if (iw + 2.0 * p > colW[c]) colW[c] = iw + 2.0 * p;
        if (ih + 2.0 * p > rowH[r]) rowH[r] = ih + 2.0 * p;
    }
    var colX = new double[nCols]; for (int c = 1; c < nCols; c++) colX[c] = colX[c - 1] + colW[c - 1] + cg;
    var rowY = new double[nRows]; for (int r = 1; r < nRows; r++) rowY[r] = rowY[r - 1] + rowH[r - 1] + rg;
    for (int i = 0; i < n; i++) { int r = i / nCols, c = i % nCols; boxes.Add(new double[] { colX[c], rowY[r], colW[c], rowH[r] }); }
    return boxes;
}

List<double[]> Leaf_DropGravity(IList<double[]> boxes, double baselineY, double gap = 0)
{
    var result = new List<double[]>();
    if (boxes == null || boxes.Count == 0 || !Leaf_Finite(baselineY)) return result;
    int n = boxes.Count;
    double g = Leaf_Finite(gap) && gap >= 0 ? gap : 0.0;
    var bx0 = new double[n]; var by0 = new double[n]; var bx1 = new double[n]; var by1 = new double[n]; var order = new int[n];
    for (int i = 0; i < n; i++)
    {
        double[] b = boxes[i];
        if (b == null || b.Length < 4 || !Leaf_Finite(b[0]) || !Leaf_Finite(b[1]) || !Leaf_Finite(b[2]) || !Leaf_Finite(b[3]))
        {
            bx0[i] = 0; by0[i] = baselineY; bx1[i] = 0; by1[i] = baselineY;
        }
        else
        {
            bx0[i] = Math.Min(b[0], b[2]); bx1[i] = Math.Max(b[0], b[2]);
            by0[i] = Math.Min(b[1], b[3]); by1[i] = Math.Max(b[1], b[3]);
        }
        order[i] = i; result.Add(new double[] { by0[i], 0.0 });
    }
    if (n > 1) Leaf_HeapSort2Key(order, by0, bx0);
    var sx0 = new double[n]; var sx1 = new double[n]; var stop = new double[n]; int sc = 0;
    for (int step = 0; step < n; step++)
    {
        Ctx.Cancel.ThrowIfCancellationRequested();
        int idx = order[step];
        double x0 = bx0[idx], y0 = by0[idx], x1 = bx1[idx], h = Math.Max(0.0, by1[idx] - y0);
        double restY = baselineY;
        for (int s = 0; s < sc; s++) if (x0 < sx1[s] - 1e-9 && x1 > sx0[s] + 1e-9) { double cand = stop[s] + g; if (cand > restY) restY = cand; }
        if (restY > y0) restY = y0;
        result[idx] = new double[] { restY, restY - y0 };
        sx0[sc] = x0; sx1[sc] = x1; stop[sc] = restY + h; sc++;
    }
    return result;
}

double Leaf_PtDist(IList<Point2d> pts, int i, int j, bool manhattan)
{
    double dx = Math.Abs(pts[i].X - pts[j].X), dy = Math.Abs(pts[i].Y - pts[j].Y);
    return manhattan ? (dx + dy) : Math.Sqrt(dx * dx + dy * dy);
}

List<int> Leaf_OrderNearest(IList<Point2d> pts, bool twoOpt = true, bool manhattan = false)
{
    var tour = new List<int>();
    if (pts == null || pts.Count == 0) return tour;
    int n = pts.Count;
    if (n <= 2) { for (int i = 0; i < n; i++) tour.Add(i); return tour; }
    int start = 0;
    for (int i = 1; i < n; i++) if (pts[i].X < pts[start].X || (pts[i].X == pts[start].X && pts[i].Y < pts[start].Y)) start = i;
    var visited = new bool[n]; var seq = new int[n];
    seq[0] = start; visited[start] = true;
    for (int step = 1; step < n; step++)
    {
        Ctx.Cancel.ThrowIfCancellationRequested();
        int cur = seq[step - 1], best = -1; double bestD = double.PositiveInfinity;
        for (int j = 0; j < n; j++) { if (visited[j]) continue; double d = Leaf_PtDist(pts, cur, j, manhattan); if (d < bestD) { bestD = d; best = j; } }
        seq[step] = best; visited[best] = true;
    }
    if (twoOpt && n >= 4)
    {
        for (int pass = 0; pass < 100; pass++)
        {
            Ctx.Cancel.ThrowIfCancellationRequested();
            bool improved = false;
            for (int i = 0; i < n - 1; i++)
            {
                Ctx.Cancel.ThrowIfCancellationRequested();
                int a = seq[i], b = seq[i + 1];
                for (int j = i + 2; j < n; j++)
                {
                    if (i == 0 && j == n - 1) continue;
                    int c = seq[j], d = seq[(j + 1) % n];
                    if (Leaf_PtDist(pts, a, c, manhattan) + Leaf_PtDist(pts, b, d, manhattan) + 1e-9 < Leaf_PtDist(pts, a, b, manhattan) + Leaf_PtDist(pts, c, d, manhattan))
                    {
                        int lo = i + 1, hi = j;
                        while (lo < hi) { int tmp = seq[lo]; seq[lo] = seq[hi]; seq[hi] = tmp; lo++; hi--; }
                        improved = true; b = seq[i + 1];
                    }
                }
            }
            if (!improved) break;
        }
    }
    for (int i = 0; i < n; i++) tour.Add(seq[i]);
    return tour;
}

double Leaf_FitInTriangleScale(double srcW, double srcH, double triSide)
{
    if (!Leaf_Finite(srcW) || !Leaf_Finite(srcH) || !Leaf_Finite(triSide) || triSide <= 0) return 0.0;
    double w = srcW > 0 ? srcW : 0.0, h = srcH > 0 ? srcH : 0.0;
    if (w <= 0 && h <= 0) return 0.0;
    double sqrt3 = Math.Sqrt(3.0);
    if (h <= 0) return (2.0 * triSide) / (3.0 * w);
    if (w <= 0) return triSide / (sqrt3 * h);
    return Math.Min(triSide / (sqrt3 * h), (2.0 * triSide) / (3.0 * (w + h / sqrt3)));
}
";
    }
}
