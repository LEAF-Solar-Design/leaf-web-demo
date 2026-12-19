using System;
using System.Collections.Generic;
using System.Linq;
using System.Text;
using System.Threading;
using LeafSolarDesign.ScriptHost;
using LeafSolarDesign.ScriptHost.Compile;
using Microsoft.CodeAnalysis;
using Microsoft.CodeAnalysis.CSharp;
using Microsoft.CodeAnalysis.CSharp.Syntax;
using Microsoft.CodeAnalysis.Operations;

namespace LeafAutomation.ToolCheck
{
    /// <summary>
    /// V19 deterministic Roslyn semantic trap gate for Branch AutoCAD scripts.
    /// Runs on user files (main.csx and user lib/*.csx), excluding lib/leaf-std.csx.
    /// Catches real AutoCAD runtime crashes, O(N^2) scans, case-sensitive layer lookups,
    /// backwards Matrix3d multiplication chains, unguarded mirroring, and unguarded nested loops.
    /// </summary>
    public static class SemanticTrapGate
    {
        private static readonly HashSet<string> CaseSensitiveStringMethods = new HashSet<string>(StringComparer.Ordinal)
        {
            "StartsWith", "EndsWith", "Equals", "Compare", "IndexOf"
        };

        private static readonly HashSet<string> LoopScanHelpers = new HashSet<string>(StringComparer.Ordinal)
        {
            "Leaf_Move", "Leaf_ByHandle"
        };

        public static IReadOnlyList<string> Scan(
            IReadOnlyDictionary<string, byte[]> files,
            ReferenceSet refs,
            CancellationToken token = default)
        {
            var sources = new Dictionary<string, string>(StringComparer.Ordinal);
            var utf8 = new UTF8Encoding(false, true);
            foreach (var file in files)
            {
                if (!file.Key.EndsWith(".csx", StringComparison.Ordinal)) continue;
                token.ThrowIfCancellationRequested();
                sources[file.Key] = utf8.GetString(file.Value);
            }
            if (!sources.TryGetValue("main.csx", out var main)) return Array.Empty<string>();

            var tree = CSharpSyntaxTree.ParseText(main, new CSharpParseOptions(kind: SourceCodeKind.Script), "main.csx", cancellationToken: token);
            var options = new CSharpCompilationOptions(
                OutputKind.DynamicallyLinkedLibrary,
                usings: new[] { "System", "System.Linq" },
                allowUnsafe: false,
                sourceReferenceResolver: new InMemorySourceResolver(sources));
            var compilation = CSharpCompilation.CreateScriptCompilation(
                "V19_" + Guid.NewGuid().ToString("N"),
                tree,
                refs.Paths.Select(p => MetadataReference.CreateFromFile(p)),
                options,
                returnType: typeof(object),
                globalsType: typeof(ToolGlobals));

            return ScanCompilation(compilation, token);
        }

        public static IReadOnlyList<string> ScanCompilation(Compilation compilation, CancellationToken token = default)
        {
            var findings = new SortedSet<string>(StringComparer.Ordinal);
            foreach (var tree in compilation.SyntaxTrees)
            {
                token.ThrowIfCancellationRequested();
                if (IsLeafStdPath(tree.FilePath)) continue;
                var model = compilation.GetSemanticModel(tree);
                var root = tree.GetRoot(token);
                ScanTree(root, model, findings, token);
            }
            return findings.ToArray();
        }

        private static bool IsLeafStdPath(string path)
        {
            if (string.IsNullOrEmpty(path)) return false;
            string norm = path.Replace('\\', '/');
            return string.Equals(norm, "lib/leaf-std.csx", StringComparison.OrdinalIgnoreCase)
                || norm.EndsWith("/lib/leaf-std.csx", StringComparison.OrdinalIgnoreCase);
        }

        private static void ScanTree(SyntaxNode root, SemanticModel model, ISet<string> findings, CancellationToken token)
        {
            var layerLocals = new HashSet<ISymbol>(SymbolEqualityComparer.Default);
            var caseSensitiveCollections = new HashSet<ISymbol>(SymbolEqualityComparer.Default);
            var mirrorLocals = new HashSet<ISymbol>(SymbolEqualityComparer.Default);
            var negDispLocals = new HashSet<ISymbol>(SymbolEqualityComparer.Default);
            var posDispLocals = new HashSet<ISymbol>(SymbolEqualityComparer.Default);
            var rotScaleLocals = new HashSet<ISymbol>(SymbolEqualityComparer.Default);

            // Pass 1: track local variables holding layer names, case-sensitive string collections,
            // Matrix3d.Mirroring values, and Matrix3d transform factors (2 passes for 1-hop propagation).
            for (int pass = 0; pass < 2; pass++)
            {
                foreach (var node in root.DescendantNodes())
                {
                    token.ThrowIfCancellationRequested();
                    if (node is VariableDeclaratorSyntax decl && decl.Initializer != null)
                    {
                        var sym = model.GetDeclaredSymbol(decl, token);
                        if (sym == null) continue;
                        var expr = decl.Initializer.Value;
                        if (IsDirectOrDerivedLayerExpr(expr, model, layerLocals, token)) layerLocals.Add(sym);
                        if (IsCaseSensitiveStringCollectionCreation(expr, model, token)) caseSensitiveCollections.Add(sym);
                        if (ContainsMirroring(expr, model, mirrorLocals, token)) mirrorLocals.Add(sym);
                        ClassifyMatrixFactor(expr, model, negDispLocals, posDispLocals, rotScaleLocals, token, out var kind);
                        if (kind == MatrixKind.NegDisp) negDispLocals.Add(sym);
                        else if (kind == MatrixKind.PosDisp) posDispLocals.Add(sym);
                        else if (kind == MatrixKind.RotOrScale) rotScaleLocals.Add(sym);
                    }
                    else if (node is AssignmentExpressionSyntax assign && assign.IsKind(SyntaxKind.SimpleAssignmentExpression))
                    {
                        var sym = model.GetSymbolInfo(assign.Left, token).Symbol;
                        if (sym == null) continue;
                        if (IsDirectOrDerivedLayerExpr(assign.Right, model, layerLocals, token)) layerLocals.Add(sym);
                        if (IsCaseSensitiveStringCollectionCreation(assign.Right, model, token)) caseSensitiveCollections.Add(sym);
                        if (ContainsMirroring(assign.Right, model, mirrorLocals, token)) mirrorLocals.Add(sym);
                        ClassifyMatrixFactor(assign.Right, model, negDispLocals, posDispLocals, rotScaleLocals, token, out var kind);
                        if (kind == MatrixKind.NegDisp) negDispLocals.Add(sym);
                        else if (kind == MatrixKind.PosDisp) posDispLocals.Add(sym);
                        else if (kind == MatrixKind.RotOrScale) rotScaleLocals.Add(sym);
                    }
                }
            }

            // Pass 2: emit V19-01 .. V19-07 diagnostics.
            foreach (var node in root.DescendantNodes())
            {
                token.ThrowIfCancellationRequested();

                // V19-01: Case-sensitive AutoCAD layer comparison (== / !=).
                if (node is BinaryExpressionSyntax bin &&
                    (bin.IsKind(SyntaxKind.EqualsExpression) || bin.IsKind(SyntaxKind.NotEqualsExpression)))
                {
                    bool leftLayer = IsDirectOrDerivedLayerExpr(bin.Left, model, layerLocals, token);
                    bool rightLayer = IsDirectOrDerivedLayerExpr(bin.Right, model, layerLocals, token);
                    if ((leftLayer && !IsCaseInvariantLiteral(bin.Right)) || (rightLayer && !IsCaseInvariantLiteral(bin.Left)))
                    {
                        Add(findings, bin.GetLocation(), "V19-01",
                            "Case-sensitive AutoCAD layer comparison. AutoCAD layer names are case-insensitive; use string.Equals(..., StringComparison.OrdinalIgnoreCase), StringComparer.OrdinalIgnoreCase, or Leaf_LockedLayers/Leaf_UnlockedEntities.");
                    }
                }

                // V19-01: Case-sensitive string methods and collection lookups on AutoCAD layers.
                if (node is InvocationExpressionSyntax inv)
                {
                    var sym = model.GetSymbolInfo(inv, token).Symbol as IMethodSymbol;
                    if (sym != null)
                    {
                        CheckLayerInvocation(inv, sym, model, layerLocals, caseSensitiveCollections, findings, token);
                        CheckLoopScanHelper(inv, sym, findings);
                        CheckMirrorTransform(inv, sym, model, mirrorLocals, findings, token);
                    }
                }

                // V19-01: Indexer access on case-sensitive Dictionary<string, T> with a layer key.
                if (node is ElementAccessExpressionSyntax elem && elem.ArgumentList.Arguments.Count == 1)
                {
                    var recvSym = model.GetSymbolInfo(elem.Expression, token).Symbol;
                    var keyExpr = elem.ArgumentList.Arguments[0].Expression;
                    if (recvSym != null && caseSensitiveCollections.Contains(recvSym) &&
                        IsDirectOrDerivedLayerExpr(keyExpr, model, layerLocals, token))
                    {
                        Add(findings, elem.GetLocation(), "V19-01",
                            "Case-sensitive Dictionary lookup on AutoCAD layer name. Construct Dictionary<string, ...>(StringComparer.OrdinalIgnoreCase) or use Leaf_LockedLayers/Leaf_UnlockedEntities.");
                    }
                }

                // V19-03: Reading Polyline.ConstantWidth outside try/catch.
                if (node is MemberAccessExpressionSyntax ma)
                {
                    if (model.GetSymbolInfo(ma, token).Symbol is IPropertySymbol prop &&
                        prop.Name == "ConstantWidth" &&
                        FullTypeName(prop.ContainingType) == "Autodesk.AutoCAD.DatabaseServices.Polyline" &&
                        !IsSimplePropertyWrite(model.GetOperation(ma, token)) &&
                        !IsInsideTryWithCatch(ma))
                    {
                        Add(findings, ma.GetLocation(), "V19-03",
                            "Reading Polyline.ConstantWidth outside try/catch throws eInvalidInput on variable-width polylines. Read GetStartWidthAt(i)/GetEndWidthAt(i), use Leaf_CopyEntity, or wrap in try/catch.");
                    }
                }

                // V19-04: Backwards Matrix3d multiplication chain.
                if (node is BinaryExpressionSyntax mul && mul.IsKind(SyntaxKind.MultiplyExpression))
                {
                    var mulType = model.GetTypeInfo(mul, token).Type;
                    if (FullTypeName(mulType) == "Autodesk.AutoCAD.Geometry.Matrix3d" &&
                        !(mul.Parent is BinaryExpressionSyntax pmul && pmul.IsKind(SyntaxKind.MultiplyExpression) &&
                          FullTypeName(model.GetTypeInfo(pmul, token).Type) == "Autodesk.AutoCAD.Geometry.Matrix3d"))
                    {
                        CheckMatrixChain(mul, model, negDispLocals, posDispLocals, rotScaleLocals, findings, token);
                    }
                }

                // V19-06: Nested loops (depth >= 2) calling Leaf_Add/AppendEntity or >O(N) work without Ctx.Cancel.
                if (IsLoopNode(node))
                {
                    CheckNestedLoopCancel(node, model, findings, token);
                }

                // V19-07: User code must not declare methods, local functions, or types starting with Leaf_.
                CheckReservedLeafDeclaration(node, findings);
            }
        }

        private static void CheckLayerInvocation(
            InvocationExpressionSyntax inv,
            IMethodSymbol sym,
            SemanticModel model,
            HashSet<ISymbol> layerLocals,
            HashSet<ISymbol> caseSensitiveCollections,
            ISet<string> findings,
            CancellationToken token)
        {
            string owner = FullTypeName(sym.ContainingType);
            var args = inv.ArgumentList.Arguments;

            // 1. string.StartsWith / EndsWith / Equals / Compare / IndexOf on layer without IgnoreCase.
            if (owner == "System.String" && CaseSensitiveStringMethods.Contains(sym.Name))
            {
                bool touchesLayer = false;
                if (!sym.IsStatic && inv.Expression is MemberAccessExpressionSyntax m)
                    touchesLayer = IsDirectOrDerivedLayerExpr(m.Expression, model, layerLocals, token);
                else if (sym.IsStatic)
                {
                    foreach (var a in args)
                        if (IsDirectOrDerivedLayerExpr(a.Expression, model, layerLocals, token)) { touchesLayer = true; break; }
                }
                // M7: Skip case-invariant char/digit/punctuation literals (e.g. layer.IndexOf('-'), layer.StartsWith("0")).
                if (touchesLayer && !sym.IsStatic && args.Count >= 1 && IsCaseInvariantLiteral(args[0].Expression))
                    return;
                if (touchesLayer && !HasIgnoreCaseComparisonArg(sym.Name, args, model, token))
                {
                    Add(findings, inv.GetLocation(), "V19-01",
                        "Case-sensitive AutoCAD layer string check (" + sym.Name + "). Pass StringComparison.OrdinalIgnoreCase or use Leaf_UnlockedEntities(tr, ms, skipLayerPrefixes).");
                }
                return;
            }

            // 2. Collection Contains / ContainsKey / TryGetValue / Add / Remove with layer key.
            if (sym.Name == "Contains" || sym.Name == "ContainsKey" || sym.Name == "TryGetValue" || sym.Name == "Add" || sym.Name == "Remove")
            {
                bool isLinqContains = owner == "System.Linq.Enumerable" && sym.Name == "Contains";
                ExpressionSyntax keyArg = null;
                ExpressionSyntax receiver = null;
                if (isLinqContains)
                {
                    if (sym.ReducedFrom != null && inv.Expression is MemberAccessExpressionSyntax m && args.Count >= 1)
                    {
                        receiver = m.Expression;
                        keyArg = args[0].Expression;
                        if (args.Count >= 2 && IsIgnoreCaseComparerExpr(args[1].Expression, model, token)) return;
                    }
                    else if (args.Count >= 2)
                    {
                        receiver = args[0].Expression;
                        keyArg = args[1].Expression;
                        if (args.Count >= 3 && IsIgnoreCaseComparerExpr(args[2].Expression, model, token)) return;
                    }
                }
                else if (inv.Expression is MemberAccessExpressionSyntax m && args.Count >= 1)
                {
                    receiver = m.Expression;
                    keyArg = args[0].Expression;
                }

                if (receiver == null || keyArg == null) return;
                if (!IsDirectOrDerivedLayerExpr(keyArg, model, layerLocals, token)) return;

                var recvType = model.GetTypeInfo(receiver, token).Type;
                string recvTypeName = FullTypeName(recvType);
                var recvSym = model.GetSymbolInfo(receiver, token).Symbol;

                bool isListOrArray = recvTypeName == "System.Collections.Generic.List`1"
                    || recvTypeName == "System.Collections.Generic.IList`1"
                    || recvType is IArrayTypeSymbol;

                if (isListOrArray && sym.Name == "Contains")
                {
                    Add(findings, inv.GetLocation(), "V19-01",
                        "Case-sensitive List/array Contains on AutoCAD layer name. Use HashSet<string>(StringComparer.OrdinalIgnoreCase) or Leaf_LockedLayers(tr) / Leaf_UnlockedEntities(tr, ms).");
                }
                else if (recvSym != null && caseSensitiveCollections.Contains(recvSym))
                {
                    Add(findings, inv.GetLocation(), "V19-01",
                        "Case-sensitive HashSet/Dictionary operation on AutoCAD layer name. Initialize with StringComparer.OrdinalIgnoreCase or use Leaf_LockedLayers(tr) / Leaf_UnlockedEntities(tr, ms).");
                }
            }
        }

        private static void CheckLoopScanHelper(InvocationExpressionSyntax inv, IMethodSymbol sym, ISet<string> findings)
        {
            if (!LoopScanHelpers.Contains(sym.Name)) return;
            if (!IsInsideLoopInSameCallable(inv)) return;
            Add(findings, inv.GetLocation(), "V19-02",
                sym.Name + " scans all of ModelSpace on every call and causes O(N^2) timeouts inside loops. Use O(1) Leaf_Place or Leaf_Translate instead, or batch handles into a single Leaf_Move call outside the loop.");
        }

        private static void CheckMirrorTransform(
            InvocationExpressionSyntax inv,
            IMethodSymbol sym,
            SemanticModel model,
            HashSet<ISymbol> mirrorLocals,
            ISet<string> findings,
            CancellationToken token)
        {
            if (sym.Name != "TransformBy") return;
            if (!InheritsFromEntity(sym.ContainingType)) return;
            if (inv.ArgumentList.Arguments.Count < 1) return;
            var arg = inv.ArgumentList.Arguments[0].Expression;
            if (!ContainsMirroring(arg, model, mirrorLocals, token)) return;
            if (IsInsideTryWithCatch(inv)) return;
            Add(findings, inv.GetLocation(), "V19-05",
                "Passing Matrix3d.Mirroring(...) to Entity.TransformBy outside try/catch mirrors text backward and risks eCannotScaleNonUniformly. Use Leaf_CopyEntity(src, xform, mirrorX: true, mirrorAxisX: ...) or guard inside try/catch.");
        }

        private static void CheckMatrixChain(
            BinaryExpressionSyntax mul,
            SemanticModel model,
            HashSet<ISymbol> negDispLocals,
            HashSet<ISymbol> posDispLocals,
            HashSet<ISymbol> rotScaleLocals,
            ISet<string> findings,
            CancellationToken token)
        {
            var factors = new List<ExpressionSyntax>();
            FlattenMultiply(mul, factors);
            if (factors.Count < 3) return;
            var kinds = new MatrixKind[factors.Count];
            for (int i = 0; i < factors.Count; i++)
                ClassifyMatrixFactor(factors[i], model, negDispLocals, posDispLocals, rotScaleLocals, token, out kinds[i]);

            // Backwards chain: negated Displacement on the left, Rotation/Scaling in the middle,
            // and non-negated Displacement on the right (strictly zero-false-positive; M-3).
            int firstNeg = -1, midRot = -1, lastPos = -1;
            for (int i = 0; i < kinds.Length; i++)
            {
                if (kinds[i] == MatrixKind.NegDisp && firstNeg < 0) firstNeg = i;
                else if (kinds[i] == MatrixKind.RotOrScale && firstNeg >= 0 && midRot < 0) midRot = i;
                else if (kinds[i] == MatrixKind.PosDisp && midRot >= 0) lastPos = i;
            }
            if (firstNeg >= 0 && midRot > firstNeg && lastPos > midRot)
            {
                Add(findings, mul.GetLocation(), "V19-04",
                    "Backwards Matrix3d multiplication order: negated offset is on the left. AutoCAD Matrix3d uses right-to-left column-vector order (Displacement(target) * Rotation * Scaling * Displacement(-center)). Use Leaf_Place or Leaf_CopyPlace instead.");
            }
        }

        private static void CheckReservedLeafDeclaration(SyntaxNode node, ISet<string> findings)
        {
            string name = null;
            Location loc = null;
            if (node is MethodDeclarationSyntax md) { name = md.Identifier.ValueText; loc = md.Identifier.GetLocation(); }
            else if (node is LocalFunctionStatementSyntax lf) { name = lf.Identifier.ValueText; loc = lf.Identifier.GetLocation(); }
            else if (node is BaseTypeDeclarationSyntax td) { name = td.Identifier.ValueText; loc = td.Identifier.GetLocation(); }
            if (name != null && name.StartsWith("Leaf_", StringComparison.Ordinal))
            {
                Add(findings, loc, "V19-07",
                    "User code must not declare a method or type starting with 'Leaf_' (" + name + "); the Leaf_ prefix is reserved for lib/leaf-std.csx. Call the built-in Leaf_* helper or rename your helper without the Leaf_ prefix.");
            }
        }

        private static void CheckNestedLoopCancel(SyntaxNode loop, SemanticModel model, ISet<string> findings, CancellationToken token)
        {
            var enclosingLoops = GetEnclosingLoopsInSameCallable(loop);
            if (enclosingLoops.Count == 0) return;

            var body = GetLoopBody(loop);
            if (body == null) return;

            bool callsAdd = LoopBodyCallsAdd(body, model, token);
            bool innerHasCancel = LoopBodyHasCancel(body, model, token);

            if (callsAdd && !innerHasCancel)
            {
                Add(findings, loop.GetLocation(), "V19-06",
                    "Nested loop calling Leaf_Add/AppendEntity without Ctx.Cancel.ThrowIfCancellationRequested() inside the loop body. Add Ctx.Cancel.ThrowIfCancellationRequested() inside the loop. Write helper functions as top-level methods (not inside class declarations) so Ctx.Cancel.ThrowIfCancellationRequested() is directly in scope.");
                return;
            }

            if (innerHasCancel) return;
            foreach (var outer in enclosingLoops)
            {
                var outerBody = GetLoopBody(outer);
                if (outerBody != null && LoopBodyHasCancel(outerBody, model, token)) return;
            }
            // Skip tiny fixed-constant inner loops (<= 4 iterations) only if outer is also fixed-constant <= 4.
            if (IsSmallConstantLoop(loop, 4) && enclosingLoops.All(l => IsSmallConstantLoop(l, 4))) return;

            // Report on the innermost unguarded nested loop to avoid duplicate spam on depth 3.
            if (body.DescendantNodes(n => !IsBoundary(n)).Any(IsLoopNode)) return;

            Add(findings, loop.GetLocation(), "V19-06",
                "Nested loop (depth >= 2) missing Ctx.Cancel.ThrowIfCancellationRequested() inside the loop body. Write helper functions as top-level methods (not inside class declarations) so Ctx.Cancel.ThrowIfCancellationRequested() is directly in scope.");
        }

        private enum MatrixKind { Other, NegDisp, PosDisp, RotOrScale }

        // H4: Iterative stack-based flatten so arbitrarily deep Matrix3d chains never overflow the stack.
        private static void FlattenMultiply(ExpressionSyntax rootExpr, List<ExpressionSyntax> outList)
        {
            var stack = new Stack<ExpressionSyntax>();
            stack.Push(rootExpr);
            while (stack.Count > 0)
            {
                var expr = UnwrapParens(stack.Pop());
                if (expr is BinaryExpressionSyntax b && b.IsKind(SyntaxKind.MultiplyExpression))
                {
                    stack.Push(b.Right);
                    stack.Push(b.Left);
                    continue;
                }
                outList.Add(expr);
            }
        }

        private static void ClassifyMatrixFactor(
            ExpressionSyntax expr,
            SemanticModel model,
            HashSet<ISymbol> negDispLocals,
            HashSet<ISymbol> posDispLocals,
            HashSet<ISymbol> rotScaleLocals,
            CancellationToken token,
            out MatrixKind kind)
        {
            kind = MatrixKind.Other;
            expr = UnwrapParens(expr);
            if (expr is IdentifierNameSyntax)
            {
                var s = model.GetSymbolInfo(expr, token).Symbol;
                if (s != null)
                {
                    if (negDispLocals.Contains(s)) { kind = MatrixKind.NegDisp; return; }
                    if (posDispLocals.Contains(s)) { kind = MatrixKind.PosDisp; return; }
                    if (rotScaleLocals.Contains(s)) { kind = MatrixKind.RotOrScale; return; }
                }
                return;
            }
            if (expr is InvocationExpressionSyntax inv &&
                model.GetSymbolInfo(inv, token).Symbol is IMethodSymbol m &&
                FullTypeName(m.ContainingType) == "Autodesk.AutoCAD.Geometry.Matrix3d")
            {
                if (m.Name == "Rotation" || m.Name == "Scaling")
                {
                    kind = MatrixKind.RotOrScale;
                    return;
                }
                if (m.Name == "Displacement" && inv.ArgumentList.Arguments.Count == 1)
                {
                    kind = IsNegatedVectorExpr(inv.ArgumentList.Arguments[0].Expression)
                        ? MatrixKind.NegDisp : MatrixKind.PosDisp;
                }
            }
        }

        private static bool IsNegatedVectorExpr(ExpressionSyntax expr)
        {
            expr = UnwrapParens(expr);
            if (expr is PrefixUnaryExpressionSyntax u && u.IsKind(SyntaxKind.UnaryMinusExpression)) return true;
            if (expr is BinaryExpressionSyntax sub && sub.IsKind(SyntaxKind.SubtractExpression))
            {
                string leftText = sub.Left.ToString();
                if (leftText.Contains("Origin") || leftText == "0" || leftText == "0.0") return true;
            }
            if (expr is ObjectCreationExpressionSyntax oc && oc.ArgumentList != null && oc.ArgumentList.Arguments.Count >= 2)
            {
                int negCount = 0;
                for (int i = 0; i < Math.Min(2, oc.ArgumentList.Arguments.Count); i++)
                {
                    var a = UnwrapParens(oc.ArgumentList.Arguments[i].Expression);
                    if (a is PrefixUnaryExpressionSyntax pu && pu.IsKind(SyntaxKind.UnaryMinusExpression)) negCount++;
                }
                if (negCount >= 2) return true;
            }
            return false;
        }

        private static bool ContainsMirroring(ExpressionSyntax expr, SemanticModel model, HashSet<ISymbol> mirrorLocals, CancellationToken token)
        {
            foreach (var n in expr.DescendantNodesAndSelf())
            {
                if (n is InvocationExpressionSyntax inv &&
                    model.GetSymbolInfo(inv, token).Symbol is IMethodSymbol m &&
                    m.Name == "Mirroring" &&
                    FullTypeName(m.ContainingType) == "Autodesk.AutoCAD.Geometry.Matrix3d")
                    return true;
                if (n is IdentifierNameSyntax id)
                {
                    var s = model.GetSymbolInfo(id, token).Symbol;
                    if (s != null && mirrorLocals.Contains(s)) return true;
                }
            }
            return false;
        }

        private static bool IsDirectOrDerivedLayerExpr(ExpressionSyntax expr, SemanticModel model, HashSet<ISymbol> layerLocals, CancellationToken token)
        {
            expr = UnwrapParens(expr);
            if (expr is BinaryExpressionSyntax coalesce && coalesce.IsKind(SyntaxKind.CoalesceExpression))
                return IsDirectOrDerivedLayerExpr(coalesce.Left, model, layerLocals, token);
            if (expr is MemberAccessExpressionSyntax ma)
            {
                if (model.GetSymbolInfo(ma, token).Symbol is IPropertySymbol prop)
                {
                    string owner = FullTypeName(prop.ContainingType);
                    if (prop.Name == "Layer" && InheritsFromEntity(prop.ContainingType)) return true;
                    if (prop.Name == "Name" && owner == "Autodesk.AutoCAD.DatabaseServices.LayerTableRecord") return true;
                }
            }
            if (expr is IdentifierNameSyntax id)
            {
                var sym = model.GetSymbolInfo(id, token).Symbol;
                if (sym != null && layerLocals.Contains(sym)) return true;
            }
            return false;
        }

        private static bool IsCaseInvariantLiteral(ExpressionSyntax expr)
        {
            expr = UnwrapParens(expr);
            if (expr.IsKind(SyntaxKind.NullLiteralExpression)) return true;
            if (expr is LiteralExpressionSyntax lit)
            {
                if (lit.IsKind(SyntaxKind.StringLiteralExpression))
                {
                    string s = lit.Token.ValueText ?? "";
                    return !s.Any(char.IsLetter);
                }
                if (lit.IsKind(SyntaxKind.CharacterLiteralExpression) && lit.Token.Value is char c)
                {
                    return !char.IsLetter(c);
                }
            }
            if (expr is MemberAccessExpressionSyntax ma && ma.Name.Identifier.ValueText == "Empty" &&
                (ma.Expression.ToString() == "string" || ma.Expression.ToString() == "String" || ma.Expression.ToString() == "System.String"))
                return true;
            return false;
        }

        private static bool IsCaseSensitiveStringCollectionCreation(ExpressionSyntax expr, SemanticModel model, CancellationToken token)
        {
            expr = UnwrapParens(expr);
            ArgumentListSyntax argList = null;
            if (expr is ObjectCreationExpressionSyntax oc) argList = oc.ArgumentList;
            else if (expr is ImplicitObjectCreationExpressionSyntax ioc) argList = ioc.ArgumentList;
            else return false;

            if (!(model.GetTypeInfo(expr, token).Type is INamedTypeSymbol type)) return false;
            string name = FullTypeName(type);
            if (name != "System.Collections.Generic.HashSet`1" && name != "System.Collections.Generic.Dictionary`2") return false;
            if (type.TypeArguments.Length == 0 || type.TypeArguments[0].SpecialType != SpecialType.System_String) return false;

            if (argList != null)
            {
                foreach (var arg in argList.Arguments)
                {
                    // M8: Only IgnoreCase comparers (not StringComparer.Ordinal!) satisfy case-insensitivity.
                    if (IsIgnoreCaseComparerExpr(arg.Expression, model, token)) return false;
                }
            }
            return true;
        }

        private static bool ImplementsStringEqualityComparer(ITypeSymbol type)
        {
            if (FullTypeName(type) == "System.Collections.Generic.IEqualityComparer`1") return true;
            if (FullTypeName(type) == "System.StringComparer") return true;
            foreach (var iface in type.AllInterfaces)
                if (FullTypeName(iface) == "System.Collections.Generic.IEqualityComparer`1") return true;
            return false;
        }

        private static bool HasIgnoreCaseComparisonArg(string methodName, SeparatedSyntaxList<ArgumentSyntax> args, SemanticModel model, CancellationToken token)
        {
            foreach (var arg in args)
            {
                var t = model.GetTypeInfo(arg.Expression, token).Type;
                if (FullTypeName(t) == "System.StringComparison")
                {
                    var sym = model.GetSymbolInfo(arg.Expression, token).Symbol;
                    if (sym != null && sym.Name.IndexOf("IgnoreCase", StringComparison.Ordinal) >= 0) return true;
                    // Unknown runtime variable of StringComparison: avoid false positive.
                    if (sym is ILocalSymbol || sym is IParameterSymbol) return true;
                }
                // M7: Recognize string.Compare(a, b, true) bool ignoreCase overload.
                if (methodName == "Compare" && t != null && t.SpecialType == SpecialType.System_Boolean)
                {
                    var cv = model.GetConstantValue(arg.Expression, token);
                    if (cv.HasValue && cv.Value is bool b && b) return true;
                }
            }
            return false;
        }

        private static bool IsIgnoreCaseComparerExpr(ExpressionSyntax expr, SemanticModel model, CancellationToken token)
        {
            var t = model.GetTypeInfo(expr, token).Type;
            if (t == null || !ImplementsStringEqualityComparer(t)) return false;
            var sym = model.GetSymbolInfo(expr, token).Symbol;
            if (sym == null) return true;
            if (sym.Name.IndexOf("IgnoreCase", StringComparison.Ordinal) >= 0) return true;
            return sym is ILocalSymbol || sym is IParameterSymbol;
        }

        private static bool IsSimplePropertyWrite(IOperation operation)
        {
            if (!(operation is IPropertyReferenceOperation)) return false;
            for (;;)
            {
                var parent = operation.Parent;
                if (parent is IConversionOperation c && c.Operand == operation ||
                    parent is IParenthesizedOperation p && p.Operand == operation)
                {
                    operation = parent;
                    continue;
                }
                return parent is ISimpleAssignmentOperation a && a.Target == operation;
            }
        }

        private static bool IsInsideTryWithCatch(SyntaxNode node)
        {
            for (var cur = node.Parent; cur != null; cur = cur.Parent)
            {
                if (IsBoundary(cur)) return false;
                if (cur is TryStatementSyntax ts && ts.Catches.Count > 0 && ts.Block.Span.Contains(node.Span))
                    return true;
            }
            return false;
        }

        private static bool IsInsideLoopInSameCallable(SyntaxNode node)
        {
            for (var cur = node.Parent; cur != null; cur = cur.Parent)
            {
                if (IsBoundary(cur)) return false;
                if (IsLoopNode(cur)) return true;
            }
            return false;
        }

        private static List<SyntaxNode> GetEnclosingLoopsInSameCallable(SyntaxNode loop)
        {
            var list = new List<SyntaxNode>();
            for (var cur = loop.Parent; cur != null; cur = cur.Parent)
            {
                if (IsBoundary(cur)) break;
                if (IsLoopNode(cur)) list.Add(cur);
            }
            return list;
        }

        private static bool IsLoopNode(SyntaxNode node) =>
            node is ForStatementSyntax || node is ForEachStatementSyntax ||
            node is ForEachVariableStatementSyntax || node is WhileStatementSyntax ||
            node is DoStatementSyntax;

        private static bool IsBoundary(SyntaxNode node) =>
            node is BaseMethodDeclarationSyntax || node is LocalFunctionStatementSyntax ||
            node is AnonymousFunctionExpressionSyntax;

        private static SyntaxNode GetLoopBody(SyntaxNode loop)
        {
            if (loop is ForStatementSyntax f) return f.Statement;
            if (loop is ForEachStatementSyntax fe) return fe.Statement;
            if (loop is ForEachVariableStatementSyntax fv) return fv.Statement;
            if (loop is WhileStatementSyntax w) return w.Statement;
            if (loop is DoStatementSyntax d) return d.Statement;
            return null;
        }

        private static bool LoopBodyHasCancel(SyntaxNode body, SemanticModel model, CancellationToken token)
        {
            foreach (var n in body.DescendantNodesAndSelf())
            {
                if (n is InvocationExpressionSyntax inv &&
                    model.GetSymbolInfo(inv, token).Symbol is IMethodSymbol m &&
                    m.Name == "ThrowIfCancellationRequested" &&
                    FullTypeName(m.ContainingType) == "System.Threading.CancellationToken")
                    return true;
                if (n is MemberAccessExpressionSyntax ma &&
                    model.GetSymbolInfo(ma, token).Symbol is IPropertySymbol p &&
                    p.Name == "IsCancellationRequested" &&
                    FullTypeName(p.ContainingType) == "System.Threading.CancellationToken")
                    return true;
            }
            return false;
        }

        private static bool LoopBodyCallsAdd(SyntaxNode body, SemanticModel model, CancellationToken token)
        {
            foreach (var n in body.DescendantNodesAndSelf())
            {
                if (n is InvocationExpressionSyntax inv &&
                    model.GetSymbolInfo(inv, token).Symbol is IMethodSymbol m)
                {
                    if (m.Name == "Leaf_Add" || m.Name == "Leaf_Label" || m.Name == "Leaf_LabelCell" || m.Name == "Leaf_FillConvexPoly")
                        return true;
                    if (m.Name == "AppendEntity" && FullTypeName(m.ContainingType) == "Autodesk.AutoCAD.DatabaseServices.BlockTableRecord")
                        return true;
                }
            }
            return false;
        }

        private static bool IsSmallConstantLoop(SyntaxNode loop, int maxBound)
        {
            if (!(loop is ForStatementSyntax f) || !(f.Condition is BinaryExpressionSyntax bin)) return false;
            if (!bin.IsKind(SyntaxKind.LessThanExpression) && !bin.IsKind(SyntaxKind.LessThanOrEqualExpression)) return false;
            if (bin.Right is LiteralExpressionSyntax lit && lit.Token.Value is int v && v >= 0 && v <= maxBound)
                return true;
            return false;
        }

        private static bool InheritsFromEntity(INamedTypeSymbol type)
        {
            for (var cur = type; cur != null; cur = cur.BaseType)
                if (FullTypeName(cur) == "Autodesk.AutoCAD.DatabaseServices.Entity") return true;
            return false;
        }

        private static string FullTypeName(ITypeSymbol type)
        {
            if (type == null) return "";
            var def = type.OriginalDefinition;
            if (def is INamedTypeSymbol nt)
            {
                string ns = nt.ContainingNamespace == null || nt.ContainingNamespace.IsGlobalNamespace
                    ? "" : nt.ContainingNamespace.ToDisplayString() + ".";
                string parent = nt.ContainingType != null ? FullTypeName(nt.ContainingType) + "." : ns;
                return parent + nt.MetadataName;
            }
            return def.ToDisplayString();
        }

        private static ExpressionSyntax UnwrapParens(ExpressionSyntax expr)
        {
            while (expr is ParenthesizedExpressionSyntax p) expr = p.Expression;
            return expr;
        }

        private static void Add(ISet<string> findings, Location location, string code, string message)
        {
            var span = location.GetLineSpan();
            string path = string.IsNullOrEmpty(span.Path) ? "main.csx" : span.Path;
            findings.Add($"{path}({span.StartLinePosition.Line + 1},{span.StartLinePosition.Character + 1}): {code}: {message}");
        }
    }
}
