using System.Collections.Immutable;
using System.Text.RegularExpressions;
using Microsoft.CodeAnalysis;
using Microsoft.CodeAnalysis.CSharp;
using Microsoft.CodeAnalysis.CSharp.Syntax;

namespace Leaf.ScriptHostGate;

public sealed record GateFinding(string File, int Line, string Message);

public static class ScriptHostGate
{
    public static MetadataReferenceResolver NoReferences { get; } = new RejectReferences();
    public static SourceReferenceResolver LibOnly(string packageDir) => new LibraryResolver(Path.GetFullPath(packageDir));

    // NoReferences also disables Roslyn's missing-assembly lookup. Supply the framework
    // facades and dependencies of the SDK and JSON signatures from the host itself.
    internal static readonly System.Reflection.Assembly[] FrameworkReferences =
    [
        System.Reflection.Assembly.Load("System.Runtime"),
        System.Reflection.Assembly.Load("System.Collections"),
        System.Reflection.Assembly.Load("System.Threading"),
        typeof(System.Dynamic.IDynamicMetaObjectProvider).Assembly,
        typeof(System.ComponentModel.ICustomTypeDescriptor).Assembly,
        typeof(System.ComponentModel.INotifyPropertyChanged).Assembly,
    ];

    private sealed class RejectReferences : MetadataReferenceResolver
    {
        public override ImmutableArray<PortableExecutableReference> ResolveReference(
            string reference, string? baseFilePath, MetadataReferenceProperties properties) => [];
        public override bool Equals(object? other) => ReferenceEquals(this, other);
        public override int GetHashCode() => typeof(RejectReferences).GetHashCode();
    }

    private static bool LibraryPath(string path) =>
        Regex.IsMatch(path.Replace('\\', '/'), @"\Alib/[a-z0-9][a-z0-9-]*\.csx\z");

    private sealed class LibraryResolver(string root) : SourceReferenceResolver
    {
        public string RelativePath(string file) => Path.GetRelativePath(root, file).Replace('\\', '/');

        public override string? NormalizePath(string path, string? baseFilePath) =>
            LibraryPath(path) ? Path.Combine(root, "lib", path[4..]) : null;

        public override string? ResolveReference(string path, string? baseFilePath)
        {
            var file = NormalizePath(path, baseFilePath);
            if (file == null || !File.Exists(file)) return null;
            foreach (var part in new[] { root, Path.Combine(root, "lib"), file })
                if ((File.GetAttributes(part) & FileAttributes.ReparsePoint) != 0) return null;
            return file;
        }

        public override Stream OpenRead(string resolvedPath)
        {
            var path = ResolveReference(RelativePath(resolvedPath), null);
            if (path == null || path != resolvedPath) throw new IOException("Invalid package library");
            return File.OpenRead(path);
        }

        public override bool Equals(object? other) => ReferenceEquals(this, other);
        public override int GetHashCode() => root.GetHashCode();
    }

    private static GateFinding Refusal(Compilation compilation, Location location, string symbol)
    {
        var span = location.GetLineSpan();
        var file = compilation.Options.SourceReferenceResolver is LibraryResolver resolver
            ? resolver.RelativePath(span.Path) : Path.GetFileName(span.Path);
        return new(file, span.StartLinePosition.Line + 1,
            $"V18 allowlist: '{symbol}' is not allowed (disk, network, process and reflection APIs are refused)");
    }

    // Resolvers and missing dynamic binder references can stop compilation before binding.
    internal static IReadOnlyList<GateFinding> SyntaxFindings(Compilation compilation, CancellationToken ct,
        bool compilationFailed = true)
    {
        var findings = new List<GateFinding>();
        foreach (var tree in compilation.SyntaxTrees)
        {
            var root = tree.GetRoot(ct);
            foreach (var trivia in root.DescendantTrivia())
            {
                if (trivia.GetStructure() is ReferenceDirectiveTriviaSyntax reference)
                    findings.Add(Refusal(compilation, reference.GetLocation(), "#r"));
                if (trivia.GetStructure() is LoadDirectiveTriviaSyntax load && !LibraryPath(load.File.ValueText))
                    findings.Add(Refusal(compilation, load.GetLocation(), "#load"));
            }
            foreach (var token in root.DescendantTokens())
                if (token.Kind() is SyntaxKind.UnsafeKeyword or SyntaxKind.ExternKeyword or SyntaxKind.FixedKeyword
                    or SyntaxKind.StackAllocKeyword || compilationFailed && token.Text == "dynamic")
                    findings.Add(Refusal(compilation, token.GetLocation(), token.ValueText));
            foreach (var node in root.DescendantNodes())
                if (node is PointerTypeSyntax or FunctionPointerTypeSyntax or DestructorDeclarationSyntax)
                    findings.Add(Refusal(compilation, node.GetLocation(), node.Kind().ToString()));
        }
        return findings;
    }

    public static IReadOnlyList<GateFinding> Scan(Compilation compilation, CancellationToken ct)
    {
        var syntax = SyntaxFindings(compilation, ct, compilationFailed: false);
        if (syntax.Count != 0) return syntax;
        var findings = new HashSet<GateFinding>();
        foreach (var tree in compilation.SyntaxTrees)
        {
            var model = compilation.GetSemanticModel(tree);
            foreach (var node in tree.GetRoot(ct).DescendantNodes())
            {
                ct.ThrowIfCancellationRequested();
                void Deny(string name) => findings.Add(Refusal(compilation, node.GetLocation(), name));
                void Check(ISymbol? symbol)
                {
                    if (symbol == null) return; // Optional lowering steps, e.g. no Dispose on arrays.
                    if (symbol is IAliasSymbol alias) { Check(alias.Target); return; }
                    if (symbol is INamespaceSymbol ns)
                    {
                        if (!ns.IsGlobalNamespace && !AllowedNamespace(ns.ToDisplayString())) Deny(ns.ToDisplayString());
                        return;
                    }
                    if (symbol is IMethodSymbol method)
                    {
                        foreach (var argument in method.TypeArguments) Check(argument);
                        symbol = method.ReducedFrom ?? method;
                    }
                    if (symbol.Name is "GetType" or "DynamicInvoke") { Deny(symbol.ToDisplayString()); return; }
                    if (symbol is IArrayTypeSymbol array) { Check(array.ElementType); return; }
                    if (symbol is ITypeParameterSymbol) return;
                    if (symbol is INamedTypeSymbol named)
                    {
                        if (!AllowedType(named)) { Deny(named.ToDisplayString()); return; }
                        foreach (var argument in named.TypeArguments) Check(argument);
                        Check(named.ContainingType);
                        return;
                    }
                    if (symbol is ITypeSymbol) { Deny(symbol.ToDisplayString()); return; }
                    if (symbol is ILocalSymbol or IParameterSymbol or IRangeVariableSymbol or IDiscardSymbol
                        or ILabelSymbol or IMethodSymbol { MethodKind: MethodKind.AnonymousFunction or MethodKind.LocalFunction })
                        return;
                    if (symbol.ContainingType is { Name: "CultureInfo" } ci
                        && ci.ContainingNamespace.ToDisplayString() == "System.Globalization"
                        && symbol.Name != "InvariantCulture")
                    { Deny(symbol.ToDisplayString()); return; }
                    if (symbol.ContainingType is not { } owner || !AllowedType(owner)) Deny(symbol.ToDisplayString());
                    else Check(owner);
                }
                void Bind(SymbolInfo info, bool required)
                {
                    Check(info.Symbol);
                    foreach (var candidate in info.CandidateSymbols) Check(candidate);
                    if (required && info.Symbol == null) Deny("unresolved " + node.Kind());
                }
                void Deconstruct(DeconstructionInfo info)
                {
                    Check(info.Method);
                    Check(info.Conversion?.MethodSymbol);
                    if (!info.Nested.IsDefault)
                        foreach (var nested in info.Nested) Deconstruct(nested);
                }
                void Dispose(ITypeSymbol? type, bool asyncDispose)
                {
                    if (type == null) { Deny("unresolved using"); return; }
                    Check(type);
                    var name = asyncDispose ? "DisposeAsync" : "Dispose";
                    var contract = compilation.GetTypeByMetadataName(asyncDispose ? "System.IAsyncDisposable" : "System.IDisposable");
                    var member = contract?.GetMembers(name).FirstOrDefault();
                    if (member != null && (SymbolEqualityComparer.Default.Equals(type, contract)
                        || type.AllInterfaces.Contains(contract, SymbolEqualityComparer.Default)))
                    {
                        Check(member);
                        Check(type.FindImplementationForInterfaceMember(member));
                        return;
                    }
                    var methods = type.GetMembers(name).OfType<IMethodSymbol>().Where(m => !m.IsStatic).ToArray();
                    if (methods.Length == 0) Deny("unresolved " + name);
                    foreach (var method in methods) Check(method);
                }

                switch (node)
                {
                    case CommonForEachStatementSyntax each:
                        var loop = model.GetForEachStatementInfo(each);
                        Check(loop.GetEnumeratorMethod);
                        Check(loop.MoveNextMethod);
                        Check(loop.CurrentProperty);
                        Check(loop.DisposeMethod);
                        Check(loop.ElementType);
                        Check(loop.ElementConversion.MethodSymbol);
                        Check(loop.CurrentConversion.MethodSymbol);
                        if (each is ForEachVariableStatementSyntax variable) Deconstruct(model.GetDeconstructionInfo(variable));
                        break;
                    case AwaitExpressionSyntax awaited:
                        var info = model.GetAwaitExpressionInfo(awaited);
                        Check(info.GetAwaiterMethod);
                        Check(info.IsCompletedProperty);
                        Check(info.GetResultMethod);
                        if (info.IsDynamic) Deny("dynamic");
                        break;
                    case UsingStatementSyntax { Expression: { } resource } statement:
                        Dispose(model.GetTypeInfo(resource, ct).Type, !statement.AwaitKeyword.IsKind(SyntaxKind.None));
                        break;
                    case VariableDeclaratorSyntax declarator when declarator.Parent?.Parent is UsingStatementSyntax
                        or LocalDeclarationStatementSyntax { UsingKeyword.RawKind: (int)SyntaxKind.UsingKeyword }:
                        Dispose((model.GetDeclaredSymbol(declarator, ct) as ILocalSymbol)?.Type,
                            declarator.Parent.Parent.ChildTokens().Any(t => t.IsKind(SyntaxKind.AwaitKeyword)));
                        break;
                    case AssignmentExpressionSyntax assignment:
                        if (assignment.IsKind(SyntaxKind.SimpleAssignmentExpression))
                            Deconstruct(model.GetDeconstructionInfo(assignment));
                        else if (assignment.Kind() is SyntaxKind.AddAssignmentExpression or SyntaxKind.SubtractAssignmentExpression
                            && model.GetSymbolInfo(assignment.Left, ct).Symbol is IEventSymbol ev)
                            Deny(ev.ToDisplayString());
                        break;
                }
                if (node is AttributeSyntax) Bind(model.GetSymbolInfo(node, ct), true);
                // The empty size of `new T[]` is an expression with no symbol or type.
                if (node is not ExpressionSyntax expression || node is OmittedArraySizeExpressionSyntax) continue;
                // Literals, built-in operators, nameof, tuples and lambdas need no member binding.
                var isNameOf = expression is InvocationExpressionSyntax
                    && model.GetOperation(expression, ct) is Microsoft.CodeAnalysis.Operations.INameOfOperation;
                Bind(model.GetSymbolInfo(expression, ct), !isNameOf && expression is InvocationExpressionSyntax
                    or BaseObjectCreationExpressionSyntax);
                var type = model.GetTypeInfo(expression, ct);
                Check(type.Type);
                Check(type.ConvertedType);
                Check(model.GetConversion(expression, ct).MethodSymbol);
                if (expression.Parent is InitializerExpressionSyntax initializer &&
                    initializer.IsKind(SyntaxKind.CollectionInitializerExpression))
                    Bind(model.GetCollectionInitializerSymbolInfo(expression, ct), true);
            }
        }
        return findings.ToArray();
    }

    private static bool AllowedNamespace(string ns) => ns is
        "Leaf" or "Leaf.Archicad" or "Leaf.Revit" or "Newtonsoft" or "Newtonsoft.Json" or "Newtonsoft.Json.Linq"
        or "System" or "System.Collections" or "System.Collections.Generic" or "System.Collections.ObjectModel"
        or "System.Linq" or "System.Text"
        or "System.Text.Json" or "System.Text.Json.Nodes" or "System.Globalization" or "System.Threading"
        or "System.Threading.Tasks" or "System.Runtime" or "System.Runtime.CompilerServices";

    private static bool AllowedType(INamedTypeSymbol type)
    {
        if (type.TypeKind == TypeKind.Error) return false;
        if (type.IsAnonymousType || type.IsTupleType || type.IsScriptClass) return true;
        // Types declared in the scanned scripts are tenant code; every member of them is scanned itself.
        if (type.OriginalDefinition.DeclaringSyntaxReferences.Length > 0) return true;
        var definition = type.OriginalDefinition;
        if (definition.ContainingNamespace.IsGlobalNamespace)
            return definition.ContainingType == null && definition.Name is "ToolContext" or "ToolGlobals";
        var ns = definition.ContainingNamespace.ToDisplayString();
        if (ns is "System.IO" or "System.Net" or "System.Diagnostics" or "System.Reflection"
            or "System.Runtime.InteropServices" || ns == "System.Threading" && definition.Name == "Thread"
            || ns == "System" && definition.Name is "Type" or "Environment" or "AppContext" or "Activator"
                or "Console" or "GC" or "Delegate") return false;
        if (ns is "Leaf.Archicad" or "Leaf.Revit" or "Newtonsoft.Json.Linq" or "System.Text.Json.Nodes"
            or "System.Linq" or "System.Collections.Generic") return true;
        if (definition.ContainingType != null) return false;
        return ns switch
        {
            "System" => definition.Name is "Void" or "Object" or "String" or "Char" or "Boolean" or "Byte"
                or "SByte" or "Int16" or "UInt16" or "Int32" or "UInt32" or "Int64" or "UInt64" or "Single"
                or "Double" or "Decimal" or "Math" or "MathF" or "Array" or "Nullable" or "ValueType" or "Enum"
                or "Tuple" or "ValueTuple" or "Range" or "Index" or "Action" or "Func" or "IComparable"
                or "IEquatable" or "IDisposable" or "IFormatProvider" or "Exception" or "ArgumentException" or "ArgumentNullException"
                or "ArgumentOutOfRangeException" or "InvalidOperationException" or "FormatException"
                or "NotSupportedException" or "OperationCanceledException" or "Convert" or "StringComparer" or "StringComparison",
            "System.Threading" => definition.Name == "CancellationToken",
            "System.Threading.Tasks" => definition.Name is "Task" or "ValueTask",
            "System.Collections" => definition.Name is "IEnumerable" or "IEnumerator",
            "System.Collections.ObjectModel" => definition.Name == "ReadOnlyCollection",
            "System.Text" => definition.Name == "StringBuilder",
            "System.Globalization" => definition.Name is "CultureInfo" or "NumberStyles",
            "System.Runtime.CompilerServices" => definition.Name == "DefaultInterpolatedStringHandler",
            _ => false,
        };
    }
}
