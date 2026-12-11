// Leaf Archicad ScriptHost: compiles and runs a cad-tool-package (tool.json + main.csx + lib/*.csx)
// against the Leaf Archicad SDK. Mirrors Branch's ScriptHost contract: globals Ctx {Ac, Args, Log, Cancel}.
// Usage: check <pkgdir>  |  run <pkgdir> [args.json] [--seed <seed.json>] [--emulate]     Output: one JSON line on stdout.
// --emulate (run only) swaps the SDK transport for the in-memory ArchicadEmulator and adds "elements" and
// "fidelity" to the output (contract leaf.host-run/v1 section 1); check and plain run are unchanged.
// --seed (emulate only) pre-populates the emulator from the project's drawing intake; seeded elements are
// visible to the tool and omitted from "elements" unless the tool moves them. No seed: behaviour unchanged.
using System.Diagnostics;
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
var result = new JObject { ["mode"] = emulate ? "emulate" : mode };
Archicad? ac = null;
ArchicadEmulator? emulator = null;
try
{
    var manifest = JObject.Parse(File.ReadAllText(Path.Combine(dir, "tool.json")));
    result["tool"] = manifest["name"]; result["version"] = manifest["version"];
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
    if (diags.Count > 0) { result["ok"] = false; result["decision"] = "compile_failed"; Console.WriteLine(result.ToString(Formatting.None)); return 1; }
    result["decision"] = "compiled";
    if (mode == "run")
    {
        JObject argObj;
        if (pos.Length > 2)
        {
            if (emulate && new FileInfo(pos[2]).Length > MaxEmulateArgsBytes) throw new InvalidOperationException("args.json exceeds 1 MiB");
            argObj = JObject.Parse(File.ReadAllText(pos[2]));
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
            ac = new Archicad(emulator);
        }
        else ac = new Archicad();
        var timeout = manifest["timeout_ms"]?.Value<int?>() ?? 60000;
        using var cts = new CancellationTokenSource(timeout);
        var g = new ToolGlobals { Ctx = new ToolContext(ac, argObj, cts.Token) };
        var sw = Stopwatch.StartNew();
        var state = await script.RunAsync(g, cts.Token);
        sw.Stop();
        // A tool that swallowed the cap exception still fails closed.
        if (emulator?.CapExceeded == true) throw new EmulatorCapExceededException();
        result["ok"] = true; result["ms"] = sw.ElapsedMilliseconds; result["archicad_calls"] = ac.Calls;
        result["returned"] = state.ReturnValue == null ? JValue.CreateNull() : JToken.FromObject(state.ReturnValue);
        AttachEmulator();
        result["log"] = new JArray(ac.LogLines);
    }
    else result["ok"] = true;
}
catch (CompilationErrorException ex) { result["ok"] = false; result["error"] = string.Join("; ", ex.Diagnostics.Select(d => d.ToString())); }
catch (Exception ex)
{
    result["ok"] = false; result["error"] = ex.GetType().Name + ": " + ex.Message;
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
Console.WriteLine(result.ToString(Formatting.None));
return result["ok"]?.Value<bool>() == true ? 0 : 1;

void AttachEmulator()
{
    if (emulator == null) return;
    result["elements"] = JToken.Parse(emulator.SnapshotElements().ToJsonString());
    result["fidelity"] = JToken.Parse(emulator.SnapshotFidelity().ToJsonString());
}

static System.Collections.Immutable.ImmutableArray<string> ImmutableArrayOf(string s) => System.Collections.Immutable.ImmutableArray.Create(s);

public sealed class ToolContext(Archicad ac, JObject args, CancellationToken cancel)
{
    public Archicad Ac { get; } = ac;
    public JObject Args { get; } = args;
    public CancellationToken Cancel { get; } = cancel;
    public void Log(string line) => Ac.Log(line);
}
public sealed class ToolGlobals { public ToolContext Ctx { get; init; } = null!; }
