using System;
using System.Collections;
using System.Collections.Generic;
using System.Globalization;
using System.Linq;
using System.Text.Json.Nodes;
using System.Text.RegularExpressions;
using System.Threading;
using Autodesk.AutoCAD.ApplicationServices;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.EditorInput;
using Autodesk.AutoCAD.Geometry;

namespace Leaf.AutoCAD.Emulator
{
    /// Raised when an emulated Editor.Get* prompt needs interactive input from Studio.
    public sealed class EmulatorPromptRequiredException : Exception
    {
        public string PromptKind { get; }
        public string PromptMessage { get; }
        public string[] Keywords { get; }
        public object DefaultValue { get; }
        public int PromptIndex { get; }

        public EmulatorPromptRequiredException(string kind, string message, int promptIndex,
            string[] keywords = null, object defaultValue = null)
            : base($"Prompt required ({kind}): {message}")
        {
            PromptKind = kind;
            PromptMessage = message ?? "";
            PromptIndex = promptIndex;
            Keywords = keywords ?? Array.Empty<string>();
            DefaultValue = defaultValue;
        }
    }
}

namespace Autodesk.AutoCAD.Runtime
{
    [Flags]
    public enum CommandFlags
    {
        Modal = 0,
        Transparent = 1,
        UsePickSet = 2,
        Redraw = 4,
        NoPerspective = 8,
        NoMultiple = 16,
        NoTileMode = 32,
        NoPaperSpace = 64,
        NoUndoMarker = 128,
        Session = 2097152,
    }

    [AttributeUsage(AttributeTargets.Method, AllowMultiple = true)]
    public sealed class CommandMethodAttribute : Attribute
    {
        public string GlobalName { get; }
        public string GroupName { get; }
        public string LocalizedNameId { get; }
        public CommandFlags Flags { get; }

        public CommandMethodAttribute(string globalName) : this(null, globalName, null, CommandFlags.Modal) { }
        public CommandMethodAttribute(string globalName, CommandFlags flags) : this(null, globalName, null, flags) { }
        public CommandMethodAttribute(string groupName, string globalName, CommandFlags flags) : this(groupName, globalName, null, flags) { }
        public CommandMethodAttribute(string groupName, string globalName, string localizedNameId, CommandFlags flags)
        {
            GroupName = groupName;
            GlobalName = globalName ?? "";
            LocalizedNameId = localizedNameId;
            Flags = flags;
        }
    }

    [AttributeUsage(AttributeTargets.Assembly, AllowMultiple = true)]
    public sealed class CommandClassAttribute : Attribute
    {
        public Type Type { get; }
        public CommandClassAttribute(Type type) { Type = type; }
    }
}

namespace Autodesk.AutoCAD.ApplicationServices
{
    public sealed class DocumentLock : IDisposable
    {
        public void Dispose() { }
    }

    public sealed class DocumentCollection : IEnumerable<Document>
    {
        private static readonly AsyncLocal<Document> Active = new AsyncLocal<Document>();

        public Document MdiActiveDocument => Active.Value;
        public int Count => Active.Value == null ? 0 : 1;

        internal static IDisposable Bind(Document doc)
        {
            var prev = Active.Value;
            Active.Value = doc;
            return new Scope(prev);
        }

        private sealed class Scope : IDisposable
        {
            private readonly Document previous;
            public Scope(Document previous) { this.previous = previous; }
            public void Dispose() { Active.Value = previous; }
        }

        public IEnumerator<Document> GetEnumerator()
        {
            if (Active.Value != null) yield return Active.Value;
        }
        IEnumerator IEnumerable.GetEnumerator() => GetEnumerator();
    }

    public static class Application
    {
        public static DocumentCollection DocumentManager { get; } = new DocumentCollection();

        internal static IDisposable BindActiveDocument(Document doc) => DocumentCollection.Bind(doc);
    }
}

namespace Autodesk.AutoCAD.DatabaseServices
{
    public enum DxfCode
    {
        Invalid = -9999,
        Operator = -4,
        Start = 0,
        Text = 1,
        BlockName = 2,
        LayerName = 8,
        LinetypeName = 6,
        Color = 62,
        Real = 40,
        Int16 = 70,
        Int32 = 90,
        ExtendedDataRegAppName = 1001,
    }

    public struct TypedValue
    {
        public short TypeCode { get; }
        public object Value { get; }

        public TypedValue(int typeCode) : this(typeCode, null) { }
        public TypedValue(int typeCode, object value)
        {
            TypeCode = (short)typeCode;
            Value = value;
        }
    }
}

namespace Autodesk.AutoCAD.EditorInput
{
    public enum PromptStatus
    {
        Cancel = -5002,
        Error = -5001,
        Keyword = -5005,
        None = 5000,
        OK = 5100,
    }

    public sealed class KeywordCollection : IEnumerable<string>
    {
        private readonly List<string> items = new List<string>();
        public int Count => items.Count;
        public void Add(string globalName) { if (!string.IsNullOrEmpty(globalName)) items.Add(globalName); }
        public void Add(string globalName, string localName) => Add(globalName);
        public void Add(string globalName, string localName, string displayName) => Add(globalName);
        public string Default { get; set; }
        public string[] ToArray() => items.ToArray();
        public IEnumerator<string> GetEnumerator() => items.GetEnumerator();
        IEnumerator IEnumerable.GetEnumerator() => GetEnumerator();
    }

    public abstract class PromptOptions
    {
        public string Message { get; set; }
        public KeywordCollection Keywords { get; } = new KeywordCollection();
        public bool AllowNone { get; set; }
        protected PromptOptions(string message) { Message = message ?? ""; }
    }

    public class PromptPointOptions : PromptOptions
    {
        public Point3d BasePoint { get; set; }
        public bool UseBasePoint { get; set; }
        public PromptPointOptions(string message) : base(message) { }
    }

    public class PromptEntityOptions : PromptOptions
    {
        private readonly HashSet<Type> allowed = new HashSet<Type>();
        public string RejectMessage { get; set; } = "";
        public PromptEntityOptions(string message) : base(message) { }
        public void SetRejectMessage(string message) => RejectMessage = message ?? "";
        public void AddAllowedClass(Type type, bool exactMatch) { if (type != null) allowed.Add(type); }
        internal bool Accepts(Entity entity) => allowed.Count == 0 || allowed.Any(t => t.IsInstanceOfType(entity));
    }

    public class PromptSelectionOptions
    {
        public string MessageForAdding { get; set; } = "Select objects:";
        public string MessageForRemoval { get; set; } = "";
        public bool SingleOnly { get; set; }
        public bool RejectObjectsOnLockedLayers { get; set; }
    }

    public class PromptDoubleOptions : PromptOptions
    {
        public double DefaultValue { get; set; }
        public bool UseDefaultValue { get; set; }
        public bool AllowNegative { get; set; } = true;
        public bool AllowZero { get; set; } = true;
        public PromptDoubleOptions(string message) : base(message) { }
    }

    public class PromptIntegerOptions : PromptOptions
    {
        public int DefaultValue { get; set; }
        public bool UseDefaultValue { get; set; }
        public bool AllowNegative { get; set; } = true;
        public bool AllowZero { get; set; } = true;
        public PromptIntegerOptions(string message) : base(message) { }
    }

    public class PromptStringOptions : PromptOptions
    {
        public string DefaultValue { get; set; } = "";
        public bool UseDefaultValue { get; set; }
        public bool AllowSpaces { get; set; }
        public PromptStringOptions(string message) : base(message) { }
    }

    public class PromptKeywordOptions : PromptOptions
    {
        public PromptKeywordOptions(string message) : base(message) { }
        public PromptKeywordOptions(string message, string keywords) : base(message)
        {
            if (!string.IsNullOrWhiteSpace(keywords))
                foreach (var kw in keywords.Split(' ', StringSplitOptions.RemoveEmptyEntries))
                    Keywords.Add(kw);
        }
    }

    public class PromptResult
    {
        public PromptStatus Status { get; }
        public string StringResult { get; }
        internal PromptResult(PromptStatus status, string value = "") { Status = status; StringResult = value ?? ""; }
    }

    public sealed class PromptPointResult : PromptResult
    {
        public Point3d Value { get; }
        internal PromptPointResult(PromptStatus status, Point3d value, string keyword = "") : base(status, keyword) { Value = value; }
    }

    public sealed class PromptEntityResult : PromptResult
    {
        public ObjectId ObjectId { get; }
        public Point3d PickedPoint { get; }
        internal PromptEntityResult(PromptStatus status, ObjectId id, Point3d picked) : base(status) { ObjectId = id; PickedPoint = picked; }
    }

    public sealed class PromptDoubleResult : PromptResult
    {
        public double Value { get; }
        internal PromptDoubleResult(PromptStatus status, double value) : base(status) { Value = value; }
    }

    public sealed class PromptIntegerResult : PromptResult
    {
        public int Value { get; }
        internal PromptIntegerResult(PromptStatus status, int value) : base(status) { Value = value; }
    }

    public sealed class SelectedObject
    {
        public ObjectId ObjectId { get; }
        internal SelectedObject(ObjectId id) { ObjectId = id; }
    }

    public sealed class SelectionSet : IEnumerable<SelectedObject>
    {
        private readonly ObjectId[] ids;
        internal SelectionSet(ObjectId[] ids) { this.ids = ids ?? Array.Empty<ObjectId>(); }
        public int Count => ids.Length;
        public SelectedObject this[int index] => new SelectedObject(ids[index]);
        public ObjectId[] GetObjectIds() => (ObjectId[])ids.Clone();
        public IEnumerator<SelectedObject> GetEnumerator() => ids.Select(id => new SelectedObject(id)).GetEnumerator();
        IEnumerator IEnumerable.GetEnumerator() => GetEnumerator();
    }

    public sealed class PromptSelectionResult
    {
        public PromptStatus Status { get; }
        public SelectionSet Value { get; }
        internal PromptSelectionResult(PromptStatus status, SelectionSet value) { Status = status; Value = value; }
    }

    public sealed class SelectionFilter
    {
        private readonly TypedValue[] values;
        public SelectionFilter(TypedValue[] values) { this.values = (TypedValue[])values?.Clone() ?? Array.Empty<TypedValue>(); }
        public TypedValue[] GetFilter() => (TypedValue[])values.Clone();

        // Reject the entire predicate, including unknown atoms under OR or NOT.
        internal bool Supported(Action<string> report)
        {
            foreach (var tv in values)
            {
                switch ((DxfCode)tv.TypeCode)
                {
                    case DxfCode.Start:
                    case DxfCode.LayerName:
                    case DxfCode.BlockName:
                    case DxfCode.Color:
                    case DxfCode.Text:
                        continue;
                    case DxfCode.Operator when tv.Value is string s &&
                        s.Trim().ToUpperInvariant() is "<OR" or "OR>" or "<AND" or "AND>" or "<NOT" or "NOT>":
                        continue;
                    default:
                        report?.Invoke($"Unsupported selection filter DXF code {tv.TypeCode}");
                        return false;
                }
            }
            return true;
        }

        internal bool Matches(Entity e)
        {
            if (values.Length == 0) return true;
            int idx = 0;
            return EvalGroup(e, ref idx, "AND");
        }

        private bool EvalGroup(Entity e, ref int idx, string op)
        {
            bool acc = op == "AND";
            while (idx < values.Length)
            {
                var tv = values[idx++];
                if (tv.TypeCode == (short)DxfCode.Operator && tv.Value is string s)
                {
                    var token = s.Trim().ToUpperInvariant();
                    if (token == "<OR")
                    {
                        bool sub = EvalGroup(e, ref idx, "OR");
                        acc = op == "AND" ? (acc && sub) : (acc || sub);
                        continue;
                    }
                    if (token == "<AND")
                    {
                        bool sub = EvalGroup(e, ref idx, "AND");
                        acc = op == "AND" ? (acc && sub) : (acc || sub);
                        continue;
                    }
                    if (token == "<NOT")
                    {
                        bool sub = !EvalGroup(e, ref idx, "AND");
                        acc = op == "AND" ? (acc && sub) : (acc || sub);
                        continue;
                    }
                    if (token == "OR>" || token == "AND>" || token == "NOT>") break;
                    continue;
                }
                bool m = MatchAtom(e, tv);
                acc = op == "AND" ? (acc && m) : (acc || m);
            }
            return acc;
        }

        private static bool MatchAtom(Entity e, TypedValue tv)
        {
            switch (tv.TypeCode)
            {
                case (short)DxfCode.Start:
                    return WildcardMatch(DxfNameOf(e), tv.Value?.ToString() ?? "");
                case (short)DxfCode.LayerName:
                    return WildcardMatch(e.Layer ?? "", tv.Value?.ToString() ?? "");
                case (short)DxfCode.BlockName:
                    return e is BlockReference br && WildcardMatch(br.Name ?? "", tv.Value?.ToString() ?? "");
                case (short)DxfCode.Color:
                    return int.TryParse(tv.Value?.ToString(), NumberStyles.Integer, CultureInfo.InvariantCulture, out var aci)
                        && e.ColorIndex == aci;
                case (short)DxfCode.Text:
                    if (e is DBText dt) return WildcardMatch(dt.TextString ?? "", tv.Value?.ToString() ?? "");
                    if (e is MText mt) return WildcardMatch(mt.Text ?? "", tv.Value?.ToString() ?? "");
                    return false;
                default:
                    return false;
            }
        }

        private static string DxfNameOf(Entity e) => e switch
        {
            Polyline => "LWPOLYLINE",
            Polyline2d => "POLYLINE",
            Polyline3d => "POLYLINE",
            Line => "LINE",
            Circle => "CIRCLE",
            Arc => "ARC",
            Solid => "SOLID",
            DBText => "TEXT",
            MText => "MTEXT",
            DBPoint => "POINT",
            BlockReference => "INSERT",
            Dimension => "DIMENSION",
            MLeader => "MULTILEADER",
            _ => e.Kind.ToUpperInvariant(),
        };

        private static bool WildcardMatch(string input, string pattern)
        {
            if (string.IsNullOrEmpty(pattern)) return true;
            foreach (var part in pattern.Split(','))
            {
                var p = part.Trim();
                if (p.Length == 0) continue;
                var rx = "^" + Regex.Escape(p).Replace("\\*", ".*").Replace("\\?", ".") + "$";
                if (Regex.IsMatch(input ?? "", rx, RegexOptions.IgnoreCase | RegexOptions.CultureInvariant))
                    return true;
            }
            return false;
        }
    }

    public sealed class Editor
    {
        private Action<string> logWriter;
        internal Action<string> ReportLimit { get; set; }
        private bool hasImpliedSelection;
        private readonly List<JsonNode> promptQueue = new List<JsonNode>();
        private readonly Dictionary<string, JsonNode> namedPrompts = new Dictionary<string, JsonNode>(StringComparer.OrdinalIgnoreCase);
        private readonly List<string> impliedHandles = new List<string>();
        private int promptCursor;

        internal Editor(Document document) { Owner = document; }
        internal Document Owner { get; }

        internal void Bind(Action<string> writer, JsonNode promptsNode = null, IEnumerable<string> implied = null)
        {
            logWriter = writer;
            promptQueue.Clear();
            namedPrompts.Clear();
            impliedHandles.Clear();
            hasImpliedSelection = false;
            promptCursor = 0;
            if (promptsNode is JsonArray arr)
            {
                foreach (var item in arr) promptQueue.Add(item);
            }
            else if (promptsNode is JsonObject obj)
            {
                foreach (var kv in obj)
                {
                    if (string.Equals(kv.Key, "implied", StringComparison.OrdinalIgnoreCase) && kv.Value is JsonArray imp)
                    {
                        hasImpliedSelection = true;
                        foreach (var h in imp) if (h is JsonValue v && v.TryGetValue<string>(out var s)) impliedHandles.Add(s);
                    }
                    else
                    {
                        namedPrompts[kv.Key] = kv.Value;
                    }
                }
            }
            if (!hasImpliedSelection && implied != null)
            {
                hasImpliedSelection = true;
                impliedHandles.AddRange(implied.Where(s => !string.IsNullOrWhiteSpace(s)));
            }
        }

        public void WriteMessage(string message)
        {
            if (string.IsNullOrEmpty(message)) return;
            foreach (var line in message.Replace("\r\n", "\n").Split('\n'))
                if (line.Length > 0) logWriter?.Invoke(line);
        }

        public void WriteMessage(string message, params object[] parameter)
            => WriteMessage(parameter == null || parameter.Length == 0 ? message : string.Format(CultureInfo.InvariantCulture, message ?? "", parameter));

        public PromptSelectionResult SelectAll() => SelectAll(null);

        public PromptSelectionResult SelectAll(SelectionFilter filter)
        {
            if (filter?.Supported(ReportLimit) == false)
                return new PromptSelectionResult(PromptStatus.Error, new SelectionSet(Array.Empty<ObjectId>()));
            var db = Owner.Database;
            var matched = new List<ObjectId>();
            foreach (var h in db.Model().EntityHandles())
            {
                if (!(db.Lookup(h) is Entity e) || e.IsErased) continue;
                if (db.Lookup(e.LayerId.H) is LayerTableRecord layer && (layer.IsFrozen || layer.IsOff)) continue;
                if (filter == null || filter.Matches(e)) matched.Add(e.ObjectId);
            }
            return matched.Count > 0
                ? new PromptSelectionResult(PromptStatus.OK, new SelectionSet(matched.ToArray()))
                : new PromptSelectionResult(PromptStatus.Error, new SelectionSet(Array.Empty<ObjectId>()));
        }

        public PromptSelectionResult SelectImplied()
        {
            var ids = ResolveHandles(impliedHandles);
            return ids.Length > 0
                ? new PromptSelectionResult(PromptStatus.OK, new SelectionSet(ids))
                : new PromptSelectionResult(PromptStatus.Error, new SelectionSet(Array.Empty<ObjectId>()));
        }

        public PromptSelectionResult GetSelection() => GetSelection(new PromptSelectionOptions(), null);
        public PromptSelectionResult GetSelection(PromptSelectionOptions options) => GetSelection(options, null);
        public PromptSelectionResult GetSelection(SelectionFilter filter) => GetSelection(new PromptSelectionOptions(), filter);

        public PromptSelectionResult GetSelection(PromptSelectionOptions options, SelectionFilter filter)
        {
            var raw = NextPrompt("selection", options?.MessageForAdding ?? "Select objects:", null, null, required: false);
            if (raw is JsonArray arr)
            {
                var handles = arr.Select(n => n?.ToString()).Where(s => !string.IsNullOrWhiteSpace(s));
                var ids = ResolveHandles(handles, filter);
                return ids.Length > 0
                    ? new PromptSelectionResult(PromptStatus.OK, new SelectionSet(ids))
                    : new PromptSelectionResult(PromptStatus.None, new SelectionSet(Array.Empty<ObjectId>()));
            }
            if (hasImpliedSelection)
            {
                var ids = ResolveHandles(impliedHandles, filter);
                return new PromptSelectionResult(ids.Length > 0 ? PromptStatus.OK : PromptStatus.None, new SelectionSet(ids));
            }
            // Fall back to SelectAll(filter) in headless emulation so non-interactive selection commands still work.
            return SelectAll(filter);
        }

        public PromptPointResult GetPoint(string message) => GetPoint(new PromptPointOptions(message));
        public PromptPointResult GetPoint(PromptPointOptions options)
        {
            var raw = NextPrompt("point", options?.Message ?? "Pick point:", options?.Keywords?.ToArray(), null);
            if (raw is JsonArray pt && pt.Count >= 2)
            {
                double x = pt[0].GetValue<double>(), y = pt[1].GetValue<double>();
                double z = pt.Count >= 3 ? pt[2].GetValue<double>() : 0;
                return new PromptPointResult(PromptStatus.OK, new Point3d(x, y, z));
            }
            if (raw is JsonValue v && v.TryGetValue<string>(out var kw))
                return new PromptPointResult(PromptStatus.Keyword, Point3d.Origin, kw);
            return new PromptPointResult(PromptStatus.Cancel, Point3d.Origin);
        }

        public PromptEntityResult GetEntity(string message) => GetEntity(new PromptEntityOptions(message));
        public PromptEntityResult GetEntity(PromptEntityOptions options)
        {
            var raw = NextPrompt("entity", options?.Message ?? "Select entity:", options?.Keywords?.ToArray(), null);
            if (raw is JsonValue v && v.TryGetValue<string>(out var handleStr))
            {
                var ids = ResolveHandles(new[] { handleStr });
                if (ids.Length > 0 && Owner.Database.Lookup(ids[0].H) is Entity e && (options == null || options.Accepts(e)))
                    return new PromptEntityResult(PromptStatus.OK, ids[0], e.Anchor);
            }
            return new PromptEntityResult(PromptStatus.Cancel, ObjectId.Null, Point3d.Origin);
        }

        public PromptDoubleResult GetDouble(string message) => GetDouble(new PromptDoubleOptions(message));
        public PromptDoubleResult GetDouble(PromptDoubleOptions options)
        {
            var raw = NextPrompt("double", options?.Message ?? "Enter number:", options?.Keywords?.ToArray(),
                options?.UseDefaultValue == true ? (object)options.DefaultValue : null, required: options?.UseDefaultValue != true);
            if (raw == null && options?.UseDefaultValue == true)
                return new PromptDoubleResult(PromptStatus.OK, options.DefaultValue);
            if (raw is JsonValue v && (v.TryGetValue<double>(out var d) || (v.TryGetValue<string>(out var s) && double.TryParse(s, NumberStyles.Float, CultureInfo.InvariantCulture, out d))))
                return new PromptDoubleResult(PromptStatus.OK, d);
            return new PromptDoubleResult(PromptStatus.Cancel, 0);
        }

        public PromptIntegerResult GetInteger(string message) => GetInteger(new PromptIntegerOptions(message));
        public PromptIntegerResult GetInteger(PromptIntegerOptions options)
        {
            var raw = NextPrompt("integer", options?.Message ?? "Enter integer:", options?.Keywords?.ToArray(),
                options?.UseDefaultValue == true ? (object)options.DefaultValue : null, required: options?.UseDefaultValue != true);
            if (raw == null && options?.UseDefaultValue == true)
                return new PromptIntegerResult(PromptStatus.OK, options.DefaultValue);
            if (raw is JsonValue v && (v.TryGetValue<int>(out var n) || (v.TryGetValue<string>(out var s) && int.TryParse(s, NumberStyles.Integer, CultureInfo.InvariantCulture, out n))))
                return new PromptIntegerResult(PromptStatus.OK, n);
            return new PromptIntegerResult(PromptStatus.Cancel, 0);
        }

        public PromptResult GetString(string message) => GetString(new PromptStringOptions(message));
        public PromptResult GetString(PromptStringOptions options)
        {
            var raw = NextPrompt("string", options?.Message ?? "Enter text:", options?.Keywords?.ToArray(),
                options?.UseDefaultValue == true ? options.DefaultValue : null, required: options?.UseDefaultValue != true);
            if (raw == null && options?.UseDefaultValue == true)
                return new PromptResult(PromptStatus.OK, options.DefaultValue);
            if (raw is JsonValue v && v.TryGetValue<string>(out var s))
                return new PromptResult(PromptStatus.OK, s);
            return new PromptResult(PromptStatus.Cancel);
        }

        public PromptResult GetKeywords(string message, params string[] globalKeywords)
        {
            var opts = new PromptKeywordOptions(message);
            foreach (var kw in globalKeywords ?? Array.Empty<string>()) opts.Keywords.Add(kw);
            return GetKeywords(opts);
        }

        public PromptResult GetKeywords(PromptKeywordOptions options)
        {
            var def = options?.Keywords?.Default;
            var raw = NextPrompt("keyword", options?.Message ?? "Choose option:", options?.Keywords?.ToArray(), def, required: string.IsNullOrEmpty(def));
            if (raw == null && !string.IsNullOrEmpty(def))
                return new PromptResult(PromptStatus.OK, def);
            if (raw is JsonValue v && v.TryGetValue<string>(out var s))
                return new PromptResult(PromptStatus.OK, s);
            return new PromptResult(PromptStatus.Cancel);
        }

        private JsonNode NextPrompt(string kind, string message, string[] keywords, object defaultValue, bool required = true)
        {
            int idx = promptCursor++;
            if (namedPrompts.TryGetValue(message ?? "", out var byMsg)) return byMsg;
            if (namedPrompts.TryGetValue(idx.ToString(CultureInfo.InvariantCulture), out var byIdx)) return byIdx;
            if (idx < promptQueue.Count) return promptQueue[idx];
            if (!required) return null;
            throw new Leaf.AutoCAD.Emulator.EmulatorPromptRequiredException(kind, message, idx, keywords, defaultValue);
        }

        private ObjectId[] ResolveHandles(IEnumerable<string> handles, SelectionFilter filter = null)
        {
            if (filter?.Supported(ReportLimit) == false) return Array.Empty<ObjectId>();
            var db = Owner.Database;
            var outIds = new List<ObjectId>();
            foreach (var raw in handles)
            {
                if (string.IsNullOrWhiteSpace(raw)) continue;
                if (!long.TryParse(raw.Trim(), NumberStyles.AllowHexSpecifier, CultureInfo.InvariantCulture, out var h)) continue;
                if (db.Lookup(h) is Entity e && !e.IsErased && (filter == null || filter.Matches(e)))
                    outIds.Add(e.ObjectId);
            }
            return outIds.ToArray();
        }
    }
}
