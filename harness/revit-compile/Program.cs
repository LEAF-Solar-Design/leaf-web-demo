using System.Diagnostics;
using System.Text.RegularExpressions;
using Leaf.Revit;
using Microsoft.CodeAnalysis;
using Microsoft.CodeAnalysis.CSharp.Scripting;
using Microsoft.CodeAnalysis.Scripting;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;

const string EmulateFlag = "--emulate";
const string SeedFlag = "--seed";
const long MaxBytes = 1 << 20;
var emulate = args.Contains(EmulateFlag);
var seedAt = Array.IndexOf(args, SeedFlag);
string? seedPath = seedAt >= 0 && seedAt + 1 < args.Length ? args[seedAt + 1] : null;
var pos = args.Where((a, i) => a != EmulateFlag && (seedAt < 0 || i != seedAt && i != seedAt + 1)).ToArray();
if (pos.Length < 2 || pos.Length > 3 || pos[0] is not ("check" or "run") || pos[0] == "check" && pos.Length != 2
    || emulate && pos[0] != "run" || seedAt >= 0 && (seedPath == null || !emulate || Array.LastIndexOf(args, SeedFlag) != seedAt))
{
    Console.WriteLine("{\"ok\":false,\"error\":\"usage: check <pkgdir> | run <pkgdir> [args.json] [--seed <seed.json>] [--emulate]\"}");
    return 2;
}
var mode = pos[0]; var dir = Path.GetFullPath(pos[1]);
var result = new JObject { ["mode"] = emulate ? "emulate" : mode };
Revit? rv = null;
RevitEmulator? emulator = null;
try
{
    var manifest = JObject.Parse(File.ReadAllText(Path.Combine(dir, "tool.json")));
    result["tool"] = manifest["name"]; result["version"] = manifest["version"];
    var source = File.ReadAllText(Path.Combine(dir, "main.csx"));
    var banned = new Regex(@"\b(System\.IO|System\.Net|System\.Diagnostics\.Process|System\.Reflection|Process\.Start|File\.|Directory\.|HttpClient|Assembly\.|#r\b)");
    foreach (var file in Directory.EnumerateFiles(dir, "*.csx", SearchOption.AllDirectories))
    {
        var text = File.ReadAllText(file);
        var match = banned.Match(text);
        if (!match.Success) continue;
        // A V18 refusal is a structured compile_failed report, so the author sees the rule, file and line to repair.
        var rel = Path.GetRelativePath(dir, file).Replace('\\', '/');
        var message = $"V18 allowlist: '{match.Value}' is not allowed (disk, network, process and reflection APIs are refused)";
        result["ok"] = false; result["decision"] = "compile_failed";
        result["diagnostics"] = new JArray(new JObject { ["code"] = "V18", ["file"] = rel,
            ["line"] = text.Take(match.Index).Count(c => c == '\n') + 1, ["message"] = message });
        result["error"] = $"{message} in {rel}";
        Console.WriteLine(result.ToString(Formatting.None));
        return 1;
    }
    var options = ScriptOptions.Default
        .WithReferences(typeof(Revit).Assembly, typeof(JObject).Assembly, typeof(Enumerable).Assembly, typeof(System.Text.Json.Nodes.JsonNode).Assembly)
        .WithImports("System", "System.Linq", "System.Collections.Generic", "Leaf.Revit", "Newtonsoft.Json.Linq")
        .WithSourceResolver(new SourceFileResolver(System.Collections.Immutable.ImmutableArray.Create(dir), dir))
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
            if (emulate && new FileInfo(pos[2]).Length > MaxBytes) throw new InvalidOperationException("args.json exceeds 1 MiB");
            argObj = JObject.Parse(File.ReadAllText(pos[2]));
        }
        else argObj = new JObject();
        if (emulate)
        {
            emulator = new RevitEmulator();
            if (seedPath != null)
            {
                if (new FileInfo(seedPath).Length > MaxBytes) throw new InvalidOperationException("drawing seed exceeds 1 MiB");
                var seed = System.Text.Json.Nodes.JsonNode.Parse(File.ReadAllText(seedPath)) as System.Text.Json.Nodes.JsonObject
                    ?? throw new InvalidOperationException("drawing seed must be a JSON object");
                emulator.Seed(seed);
            }
            rv = new Revit(emulator);
        }
        else rv = new Revit();
        var timeout = manifest["timeout_ms"]?.Value<int?>() ?? 60000;
        using var cts = new CancellationTokenSource(timeout);
        var globals = new ToolGlobals { Ctx = new ToolContext(rv, argObj, cts.Token) };
        var sw = Stopwatch.StartNew();
        var state = await script.RunAsync(globals, cts.Token);
        sw.Stop();
        if (emulator?.CapExceeded == true) throw new EmulatorCapExceededException();
        result["ok"] = true; result["ms"] = sw.ElapsedMilliseconds; result["revit_calls"] = rv.Calls;
        result["returned"] = state.ReturnValue == null ? JValue.CreateNull() : JToken.FromObject(state.ReturnValue);
        AttachEmulator(); result["log"] = new JArray(rv.LogLines);
    }
    else result["ok"] = true;
}
catch (CompilationErrorException ex) { result["ok"] = false; result["error"] = string.Join("; ", ex.Diagnostics.Select(d => d.ToString())); }
catch (Exception ex)
{
    result["ok"] = false; result["error"] = ex.GetType().Name + ": " + ex.Message;
    if (ex is LeafPieceException piece)
        result["piece_error"] = new JObject { ["code"] = piece.Code, ["message"] = piece.Detail, ["arg"] = piece.Arg };
    if (emulator?.CapExceeded == true)
        result = new JObject { ["ok"] = false, ["mode"] = "emulate", ["tool"] = result["tool"],
            ["version"] = result["version"], ["error"] = "emulator_cap_exceeded",
            ["fidelity"] = JToken.Parse(emulator.SnapshotFidelity().ToJsonString()) };
    else if (emulator != null && rv != null)
    {
        result["revit_calls"] = rv.Calls; AttachEmulator(); result["log"] = new JArray(rv.LogLines);
    }
}
finally { rv?.Dispose(); }
Console.WriteLine(result.ToString(Formatting.None));
return result["ok"]?.Value<bool>() == true ? 0 : 1;

void AttachEmulator()
{
    if (emulator == null) return;
    result["elements"] = JToken.Parse(emulator.SnapshotElements().ToJsonString());
    result["delta"] = JToken.Parse(emulator.SnapshotDelta().ToJsonString());
    result["plan_lines"] = new JArray();
    result["fidelity"] = JToken.Parse(emulator.SnapshotFidelity().ToJsonString());
}

public sealed class ToolContext(Revit rv, JObject args, CancellationToken cancel)
{
    public global::Leaf.Revit.Leaf Leaf { get; } = new(rv, cancel);
    public Revit Rv { get; } = rv;
    public JObject Args { get; } = args;
    public CancellationToken Cancel { get; } = cancel;
    public void Log(string line) => Rv.Log(line);
}
public sealed class ToolGlobals { public ToolContext Ctx { get; init; } = null!; }
