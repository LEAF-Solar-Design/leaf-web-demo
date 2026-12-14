// Leaf Archicad ScriptHost: compiles and runs a cad-tool-package (tool.json + main.csx + lib/*.csx)
// against the Leaf Archicad SDK. Mirrors Branch's ScriptHost contract: globals Ctx {Ac, Leaf, Args, Log, Cancel}.
// Usage: check <pkgdir>  |  run <pkgdir> [args.json] [--seed <seed.json>] [--emulate]     Output: one JSON line on stdout.
// --emulate (run only) swaps the SDK transport for the in-memory ArchicadEmulator and adds "elements" and
// "fidelity" to the output (contract leaf.host-run/v1 section 1); check and plain run are unchanged.
// --seed (emulate only) pre-populates the emulator from the project's drawing intake; seeded elements are
// visible to the tool and omitted from "elements" unless the tool moves them. No seed: behaviour unchanged.
using System.Diagnostics;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using Leaf.Archicad;
using Microsoft.CodeAnalysis;
using Microsoft.CodeAnalysis.CSharp.Scripting;
using Microsoft.CodeAnalysis.Scripting;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;

const string EmulateFlag = "--emulate";
const string SeedFlag = "--seed";
const long MaxEmulateArgsBytes = 1 << 20;   // emulate mode: args.json above 1 MiB fails closed
const long MaxSeedBytes = 1 << 20;          // drawing seed above 1 MiB fails closed
if (args.Contains("--server"))
{
    const string usage = "{\"ok\":false,\"error\":\"usage: --server [--idle-ms <ms>] [--max-requests <n>]\"}";
    int idleMs = 300_000, maxRequests = 500;
    bool idleSeen = false, maxSeen = false, valid = args.Length > 0 && args[0] == "--server";
    for (int i = 1; valid && i < args.Length; i++)
    {
        if (args[i] == "--idle-ms" && !idleSeen && i + 1 < args.Length
            && int.TryParse(args[++i], out var value) && value >= 100 && value <= 3_600_000)
        { idleMs = value; idleSeen = true; }
        else if (args[i] == "--max-requests" && !maxSeen && i + 1 < args.Length
            && int.TryParse(args[++i], out var count) && count >= 1 && count <= 10_000)
        { maxRequests = count; maxSeen = true; }
        else valid = false;
    }
    if (!valid) { Console.WriteLine(usage); return 2; }
    using var input = new StreamReader(Console.OpenStandardInput(), new UTF8Encoding(false, true));
    using var protocolOut = new StreamWriter(Console.OpenStandardOutput(), new UTF8Encoding(false)) { NewLine = "\n", AutoFlush = true };
    Console.SetOut(TextWriter.Null);
    protocolOut.WriteLine("{\"ready\":true,\"protocol\":1}");
    var cache = new RunnerCache();
    for (int handled = 0; handled < maxRequests; handled++)
    {
        var read = input.ReadLineAsync();
        if (await Task.WhenAny(read, Task.Delay(idleMs)) != read) return 0;
        var line = await read;
        if (line == null) return 0;
        string requestDir;
        string? requestArgsPath, requestSeedPath;
        try
        {
            if (line.Length > 65_536) throw new FormatException();
            var doc = JObject.Parse(line);
            if (doc.Properties().Any(p => p.Name != "dir" && p.Name != "argsPath" && p.Name != "seedPath")
                || doc["dir"]?.Type != JTokenType.String || string.IsNullOrWhiteSpace((string?)doc["dir"])
                || (doc["argsPath"] != null && doc["argsPath"]!.Type != JTokenType.String && doc["argsPath"]!.Type != JTokenType.Null)
                || (doc["seedPath"] != null && doc["seedPath"]!.Type != JTokenType.String && doc["seedPath"]!.Type != JTokenType.Null)) throw new FormatException();
            requestDir = (string)doc["dir"]!; requestArgsPath = (string?)doc["argsPath"]!; requestSeedPath = (string?)doc["seedPath"]!;
        }
        catch
        {
            protocolOut.WriteLine("{\"ok\":false,\"mode\":\"emulate\",\"error\":\"invalid_request\"}");
            return 1;
        }
        var response = await RunOnceAsync("run", requestDir, requestArgsPath, requestSeedPath, true, cache);
        protocolOut.WriteLine(response.ToString(Formatting.None));
        var error = response["error"]?.Value<string>();
        if (error is "emulator_cap_exceeded" or "timeout" or "host_error") return 0;
    }
    return 0;
}
var emulate = args.Contains(EmulateFlag);
var seedAt = Array.IndexOf(args, SeedFlag);
string? seedPath = seedAt >= 0 && seedAt + 1 < args.Length ? args[seedAt + 1] : null;
var pos = args.Where((a, i) => a != EmulateFlag && (seedAt < 0 || (i != seedAt && i != seedAt + 1))).ToArray();
if (pos.Length < 2 || (emulate && pos[0] != "run") || (seedAt >= 0 && (seedPath == null || !emulate
    || Array.LastIndexOf(args, SeedFlag) != seedAt)))
{
    Console.WriteLine("{\"ok\":false,\"error\":\"usage: check <pkgdir> | run <pkgdir> [args.json] [--seed <seed.json>] [--emulate]\"}");
    return 2;
}
var mode = pos[0]; var dir = Path.GetFullPath(pos[1]);
var result = await RunOnceAsync(mode, dir, pos.Length > 2 ? pos[2] : null, seedPath, emulate, null);
Console.WriteLine(result.ToString(Formatting.None));
return result["ok"]?.Value<bool>() == true ? 0 : 1;

static async Task<JObject> RunOnceAsync(string mode, string dir, string? argsPath, string? seedPath, bool emulate, RunnerCache? cache)
{
var result = new JObject { ["mode"] = emulate ? "emulate" : mode };
Archicad? ac = null;
ArchicadEmulator? emulator = null;
PreviewTransport? preview = null;
try
{
    var manifest = JObject.Parse(File.ReadAllText(Path.Combine(dir, "tool.json")));
    result["tool"] = manifest["name"]; result["version"] = manifest["version"];
    var digest = cache == null ? null : PackageDigest(dir);
    var runner = digest == null ? null : cache!.Get(digest);
    if (runner == null)
    {
    var source = File.ReadAllText(Path.Combine(dir, "main.csx"));
    // Deny list: an authored tool may only talk to Archicad through Ctx.Ac (fails closed).
    var banned = new Regex(@"\b(System\.IO|System\.Net|System\.Diagnostics\.Process|System\.Reflection|Process\.Start|File\.|Directory\.|HttpClient|Assembly\.|#r\b)");
    foreach (var f in Directory.EnumerateFiles(dir, "*.csx", SearchOption.AllDirectories))
    {
        var m = banned.Match(File.ReadAllText(f));
        if (m.Success) throw new InvalidOperationException($"V18 allowlist: '{m.Value}' in {Path.GetRelativePath(dir, f)}");
    }
    var options = ScriptOptions.Default
        // System.Text.Json: Ctx.Ac.Call and GetDetails return System.Text.Json.Nodes types.
        .WithReferences(typeof(Archicad).Assembly, typeof(JObject).Assembly, typeof(Enumerable).Assembly, typeof(System.Text.Json.Nodes.JsonNode).Assembly)
        .WithImports("System", "System.Linq", "System.Collections.Generic", "Leaf.Archicad", "Newtonsoft.Json.Linq")
        .WithSourceResolver(new SourceFileResolver(ImmutableArrayOf(dir), dir))
        .WithFilePath(Path.Combine(dir, "main.csx"));
    var script = CSharpScript.Create<object>(source, options, typeof(ToolGlobals));
    var diags = script.Compile().Where(d => d.Severity == DiagnosticSeverity.Error).ToList();
    result["diagnostics"] = new JArray(diags.Select(d => new JObject
    {
        ["code"] = d.Id, ["file"] = Path.GetFileName(d.Location.SourceTree?.FilePath ?? "main.csx"),
        ["line"] = d.Location.GetLineSpan().StartLinePosition.Line + 1, ["message"] = d.GetMessage(),
    }));
    if (diags.Count > 0) { result["ok"] = false; result["decision"] = "compile_failed"; return result; }
    runner = script.CreateDelegate();
    if (digest != null) cache!.Put(digest, runner);
    }
    else result["diagnostics"] = new JArray();
    result["decision"] = "compiled";
    if (mode == "run")
    {
        JObject argObj;
        if (argsPath != null)
        {
            if (emulate && new FileInfo(argsPath).Length > MaxEmulateArgsBytes) throw new InvalidOperationException("args.json exceeds 1 MiB");
            argObj = JObject.Parse(File.ReadAllText(argsPath));
        }
        else argObj = new JObject();
        if (emulate)
        {
            emulator = new ArchicadEmulator();
            if (seedPath != null)
            {
                if (new FileInfo(seedPath).Length > MaxSeedBytes) throw new InvalidOperationException("drawing seed exceeds 1 MiB");
                var seed = System.Text.Json.Nodes.JsonNode.Parse(File.ReadAllText(seedPath)) as System.Text.Json.Nodes.JsonObject
                    ?? throw new InvalidOperationException("drawing seed must be a JSON object");
                emulator.Seed(seed);
            }
            preview = new PreviewTransport(emulator);
            ac = new Archicad(preview);
        }
        else ac = new Archicad();
        var timeout = manifest["timeout_ms"]?.Value<int?>() ?? 60000;
        using var cts = new CancellationTokenSource(timeout);
        var g = new ToolGlobals { Ctx = new ToolContext(ac, argObj, cts.Token) };
        var sw = Stopwatch.StartNew();
        var returned = await runner(g, cts.Token);
        sw.Stop();
        // A tool that swallowed the cap exception still fails closed.
        if (emulator?.CapExceeded == true) throw new EmulatorCapExceededException();
        result["ok"] = true; result["ms"] = sw.ElapsedMilliseconds; result["archicad_calls"] = ac.Calls;
        result["returned"] = returned == null ? JValue.CreateNull() : JToken.FromObject(returned);
        AttachEmulator();
        result["log"] = new JArray(ac.LogLines);
    }
    else result["ok"] = true;
}
catch (CompilationErrorException ex) { result["ok"] = false; result["error"] = string.Join("; ", ex.Diagnostics.Select(d => d.ToString())); }
catch (Exception ex)
{
    result["ok"] = false; result["error"] = ex.GetType().Name + ": " + ex.Message;
    if (ex is OperationCanceledException) result["error"] = "timeout";
    if (emulator?.CapExceeded == true)
        result = new JObject
        {
            ["ok"] = false, ["mode"] = "emulate", ["tool"] = result["tool"], ["version"] = result["version"],
            ["error"] = "emulator_cap_exceeded", ["fidelity"] = JToken.Parse(emulator.SnapshotFidelity().ToJsonString()),
        };
    else if (emulator != null && ac != null)
    {
        // The tool failed mid-run: still report what the emulator saw (fidelity names unsupported commands).
        result["archicad_calls"] = ac.Calls;
        AttachEmulator();
        result["log"] = new JArray(ac.LogLines);
    }
}
finally { ac?.Dispose(); }
return result;

void AttachEmulator()
{
    if (emulator == null) return;
    if (preview != null) result["non_read_calls"] = preview.NonReadCalls;
    result["elements"] = JToken.Parse(emulator.SnapshotElements().ToJsonString());
    result["fidelity"] = JToken.Parse(emulator.SnapshotFidelity().ToJsonString());
}

static System.Collections.Immutable.ImmutableArray<string> ImmutableArrayOf(string s) => System.Collections.Immutable.ImmutableArray.Create(s);
}

static string PackageDigest(string dir)
{
    if (!Directory.Exists(dir)) throw new IOException("package directory not found");
    var options = new EnumerationOptions { RecurseSubdirectories = true, AttributesToSkip = 0, MaxRecursionDepth = 8 };
    foreach (var directory in Directory.EnumerateDirectories(dir, "*", options))
        if ((new DirectoryInfo(directory).Attributes & FileAttributes.ReparsePoint) != 0)
            throw new IOException("package directories must not be links");
    var paths = Directory.EnumerateFiles(dir, "*", options).Select(p => (Path: p, Relative: Path.GetRelativePath(dir, p).Replace('\\', '/')))
        .Where(p => p.Relative != "_args.json" && p.Relative != "_seed.json").OrderBy(p => p.Relative, StringComparer.Ordinal).ToArray();
    if (paths.Length > 64) throw new IOException("V16: more than 64 files");
    long total = 0;
    using var hash = IncrementalHash.CreateHash(HashAlgorithmName.SHA256);
    foreach (var (path, relative) in paths)
    {
        var info = new FileInfo(path);
        if ((info.Attributes & FileAttributes.ReparsePoint) != 0) throw new IOException("package files must not be links: " + relative);
        total += info.Length;
        if (total > 4L * 1024 * 1024) throw new IOException("V16: package exceeds 4 MiB");
        var bytes = File.ReadAllBytes(path);
        hash.AppendData(Encoding.UTF8.GetBytes(relative));
        hash.AppendData(new byte[] { 0 });
        hash.AppendData(BitConverter.GetBytes(bytes.Length));
        hash.AppendData(bytes);
    }
    return Convert.ToHexString(hash.GetHashAndReset());
}

sealed class RunnerCache
{
    private readonly Dictionary<string, (LinkedListNode<string> Node, ScriptRunner<object> Runner)> entries = new(StringComparer.Ordinal);
    private readonly LinkedList<string> order = new();
    public ScriptRunner<object>? Get(string digest)
    {
        if (!entries.TryGetValue(digest, out var item)) return null;
        order.Remove(item.Node);
        order.AddLast(item.Node);
        return item.Runner;
    }
    public void Put(string digest, ScriptRunner<object> runner)
    {
        var node = order.AddLast(digest);
        entries[digest] = (node, runner);
        if (entries.Count > 16) { entries.Remove(order.First!.Value); order.RemoveFirst(); }
    }
}

public sealed class ToolContext(Archicad ac, JObject args, CancellationToken cancel)
{
    public Archicad Ac { get; } = ac;
    /// The Leaf Pieces v1 verbs over the same connection (Sdk/LeafPieces.cs).
    public LeafPieces Leaf { get; } = new(ac);
    public JObject Args { get; } = args;
    public CancellationToken Cancel { get; } = cancel;
    public void Log(string line) => Ac.Log(line);
}
// Count attempts before dispatch. A create followed by a delete leaves an empty
// snapshot. Unknown commands and viewport changes are not proven reads.
internal sealed class PreviewTransport(ArchicadEmulator inner) : ITransport
{
    private long _nonReadCalls;
    public long NonReadCalls => System.Threading.Interlocked.Read(ref _nonReadCalls);

    public System.Text.Json.Nodes.JsonNode Execute(string command, System.Text.Json.Nodes.JsonObject parameters)
    {
        if (command is not ("GetAttributesByType" or "GetElementsByType" or "GetSelectedElements" or "GetDetailsOfElements"))
            System.Threading.Interlocked.Increment(ref _nonReadCalls);
        return inner.Execute(command, parameters);
    }
}

public sealed class ToolGlobals { public ToolContext Ctx { get; init; } = null!; }
