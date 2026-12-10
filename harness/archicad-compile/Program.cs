// Leaf Archicad ScriptHost: compiles and runs a cad-tool-package (tool.json + main.csx + lib/*.csx)
// against the Leaf Archicad SDK. Mirrors Branch's ScriptHost contract: globals Ctx {Ac, Args, Log, Cancel}.
// Usage: check <pkgdir>  |  run <pkgdir> [args.json]     Output: one JSON line on stdout.
using System.Diagnostics;
using System.Text.RegularExpressions;
using Leaf.Archicad;
using Microsoft.CodeAnalysis;
using Microsoft.CodeAnalysis.CSharp.Scripting;
using Microsoft.CodeAnalysis.Scripting;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;

if (args.Length < 2) { Console.WriteLine("{\"ok\":false,\"error\":\"usage: check|run <pkgdir> [args.json]\"}"); return 2; }
var mode = args[0]; var dir = Path.GetFullPath(args[1]);
var result = new JObject { ["mode"] = mode };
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
        .WithReferences(typeof(Archicad).Assembly, typeof(JObject).Assembly, typeof(Enumerable).Assembly)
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
        var argObj = args.Length > 2 ? JObject.Parse(File.ReadAllText(args[2])) : new JObject();
        using var ac = new Archicad();
        var timeout = manifest["timeout_ms"]?.Value<int?>() ?? 60000;
        using var cts = new CancellationTokenSource(timeout);
        var g = new ToolGlobals { Ctx = new ToolContext(ac, argObj, cts.Token) };
        var sw = Stopwatch.StartNew();
        var state = await script.RunAsync(g, cts.Token);
        sw.Stop();
        result["ok"] = true; result["ms"] = sw.ElapsedMilliseconds; result["archicad_calls"] = ac.Calls;
        result["returned"] = state.ReturnValue == null ? JValue.CreateNull() : JToken.FromObject(state.ReturnValue);
        result["log"] = new JArray(ac.LogLines);
    }
    else result["ok"] = true;
}
catch (CompilationErrorException ex) { result["ok"] = false; result["error"] = string.Join("; ", ex.Diagnostics.Select(d => d.ToString())); }
catch (Exception ex) { result["ok"] = false; result["error"] = ex.GetType().Name + ": " + ex.Message; }
Console.WriteLine(result.ToString(Formatting.None));
return result["ok"]?.Value<bool>() == true ? 0 : 1;

static System.Collections.Immutable.ImmutableArray<string> ImmutableArrayOf(string s) => System.Collections.Immutable.ImmutableArray.Create(s);

public sealed class ToolContext(Archicad ac, JObject args, CancellationToken cancel)
{
    public Archicad Ac { get; } = ac;
    public JObject Args { get; } = args;
    public CancellationToken Cancel { get; } = cancel;
    public void Log(string line) => Ac.Log(line);
}
public sealed class ToolGlobals { public ToolContext Ctx { get; init; } = null!; }
