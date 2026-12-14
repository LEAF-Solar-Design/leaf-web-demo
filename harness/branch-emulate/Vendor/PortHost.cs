// Below this block is a byte-identical copy of LEAF-Solar-Design/utility-estimation
// cshost/Ports/PortHost.cs at 65c4f76a2ad8b04a69cd9d16a1acddd760407ddb.
// scripts/port_branch.py, ports.json and tools/branch_port are upstream paths
// that do not exist in this repo. To refresh, copy the upstream file and keep this block.
// Branch ports: registers every entry of ports.json as a host module, without generated code.
//
// ports.json is embedded at build time, every ported type is compiled from the repo, and
// nothing is loaded by path at run time. scripts/port_branch.py is the only writer of
// ports.json. The host's own /invoke and /manifest routes stay as they are: a matcher policy
// swaps in a port's endpoint when ?module= names a port, after the host's origin checks, and
// the manifest wrapper appends the port entries. With no ports the served bytes do not change.
//
// Contract: arguments and results are bounded (64 MB, depth 32, 1,000,000 elements), numbers
// are finite, unknown or missing arguments are INVALID_ARGS, result cycles are refused, and a
// call past its time limit returns TIMEOUT. A timed-out call cannot be killed: it is told to
// stop through its CancellationToken (when it takes one) and left behind, and a port with too
// many calls left behind refuses new ones.
//
// tools/branch_port compiles this file too (LEAF_PORT_TOOL), so recorded golden values go
// through the same binder and serializer as a real call.
using System;
using System.Buffers;
using System.Collections;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Runtime.CompilerServices;
using System.Runtime.ExceptionServices;
using System.Text;
using System.Text.Encodings.Web;
using System.Text.Json;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;
#if !LEAF_PORT_TOOL
using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Hosting;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Http.Features;
using Microsoft.AspNetCore.Routing;
using Microsoft.AspNetCore.Routing.Matching;
using Microsoft.Extensions.DependencyInjection;

[assembly: HostingStartup(typeof(LeafPorts.PortHostingStartup))]
#endif

namespace LeafPorts
{
    /// <summary>The caller's arguments do not fit the port's method.</summary>
    internal sealed class PortArgsException : Exception
    {
        public PortArgsException(string message) : base(message) { }
    }

    /// <summary>The method ran but its result cannot be sent.</summary>
    internal sealed class PortResultException : Exception
    {
        public PortResultException(string message) : base(message) { }
    }

    internal static class PortLimits
    {
        public const int MaxBytes = 64 * 1024 * 1024;
        public const int MaxDepth = 32;
        public const int MaxElements = 1_000_000;
        public const double DefaultTimeoutSeconds = 60.0;
        public const double MaxTimeoutSeconds = 3600.0;
        public const int MaxAbandonedPerPort = 4;
        public const int MaxRunning = 16;
        public const int WorkerStackBytes = 16 * 1024 * 1024;
    }

    // ---------------------------------------------------------------- JSON -> arguments
    internal static class PortBinder
    {
        /// <summary>Parses a request body into an object. Bounds are checked before the document
        /// is built, so an oversized body never allocates a document.</summary>
        public static JsonDocument Parse(ReadOnlyMemory<byte> body)
        {
            if (body.Length > PortLimits.MaxBytes)
                throw new PortArgsException("the request is larger than 64 MB");
            var span = body.Span;
            if (span.Length >= 3 && span[0] == 0xEF && span[1] == 0xBB && span[2] == 0xBF) body = body.Slice(3);
            bool blank = true;
            foreach (byte b in body.Span)
                if (b != (byte)' ' && b != (byte)'\t' && b != (byte)'\r' && b != (byte)'\n') { blank = false; break; }
            if (blank) body = new byte[] { (byte)'{', (byte)'}' };
            try
            {
                CountElements(body.Span);
                var document = JsonDocument.Parse(body, new JsonDocumentOptions { MaxDepth = PortLimits.MaxDepth });
                if (document.RootElement.ValueKind == JsonValueKind.Object) return document;
                document.Dispose();
            }
            catch (JsonException ex)
            {
                throw new PortArgsException("the request is not valid JSON within depth 32: " + ex.Message);
            }
            throw new PortArgsException("the request must be a JSON object of arguments");
        }

        private static void CountElements(ReadOnlySpan<byte> utf8)
        {
            var reader = new Utf8JsonReader(utf8, new JsonReaderOptions { MaxDepth = PortLimits.MaxDepth });
            int count = 0;
            while (reader.Read())
            {
                switch (reader.TokenType)
                {
                    case JsonTokenType.EndArray:
                    case JsonTokenType.EndObject:
                    case JsonTokenType.PropertyName:
                        continue;
                }
                if (++count > PortLimits.MaxElements)
                    throw new PortArgsException("the request has more than 1,000,000 elements");
            }
        }

        /// <summary>Binds an argument object to a parameter list by name (case-insensitive).</summary>
        public static object[] BindParameters(JsonElement args, ParameterInfo[] parameters, CancellationToken cancel)
        {
            var given = ReadObject(args, "arguments");
            var values = new object[parameters.Length];
            for (int i = 0; i < parameters.Length; i++)
            {
                var p = parameters[i];
                if (p.ParameterType == typeof(CancellationToken)) { values[i] = cancel; continue; }
                if (given.Remove(p.Name, out var value)) values[i] = Bind(value, p.ParameterType, p.Name);
                else if (p.HasDefaultValue) values[i] = DefaultOf(p);
                else throw new PortArgsException($"missing argument '{p.Name}'");
            }
            foreach (var name in given.Keys) throw new PortArgsException($"unknown argument '{name}'");
            return values;
        }

        private static object DefaultOf(ParameterInfo p)
        {
            object value = p.DefaultValue;
            var plain = Nullable.GetUnderlyingType(p.ParameterType) ?? p.ParameterType;
            if (value != null && plain.IsEnum) return Enum.ToObject(plain, value);
            if (value == null && p.ParameterType.IsValueType && Nullable.GetUnderlyingType(p.ParameterType) == null)
                return Activator.CreateInstance(p.ParameterType);
            return value;
        }

        private static Dictionary<string, JsonElement> ReadObject(JsonElement e, string path)
        {
            if (e.ValueKind != JsonValueKind.Object) throw new PortArgsException($"{path} must be an object");
            var result = new Dictionary<string, JsonElement>(StringComparer.OrdinalIgnoreCase);
            foreach (var property in e.EnumerateObject())
                if (!result.TryAdd(property.Name, property.Value))
                    throw new PortArgsException($"{path} names '{property.Name}' twice");
            return result;
        }

        public static object Bind(JsonElement e, Type type, string path)
        {
            var underlying = Nullable.GetUnderlyingType(type);
            if (underlying != null) return e.ValueKind == JsonValueKind.Null ? null : Bind(e, underlying, path);
            if (e.ValueKind == JsonValueKind.Null)
            {
                if (type.IsValueType) throw new PortArgsException($"{path} must not be null");
                return null;
            }
            if (type.IsEnum) return BindEnum(e, type, path);
            if (type == typeof(string)) return Text(e, path);
            if (type == typeof(char))
            {
                var s = Text(e, path);
                return s.Length == 1 ? s[0] : throw new PortArgsException($"{path} must be one character");
            }
            if (type == typeof(bool))
            {
                if (e.ValueKind == JsonValueKind.True) return true;
                if (e.ValueKind == JsonValueKind.False) return false;
                throw new PortArgsException($"{path} must be true or false");
            }
            if (PortTypes.IsNumber(type)) return BindNumber(e, type, path);
            if (type.IsArray) return BindArray(e, type, path);
            if (PortTypes.IsTuple(type)) return BindTuple(e, type, path);
            if (PortTypes.TryListElement(type, out var element, out bool set)) return BindList(e, element, set, path);
            if (PortTypes.TryDictionary(type, out var key, out var val)) return BindDictionary(e, key, val, path);
            var reason = PortTypes.ObjectProblem(type);
            if (reason != null) throw new PortArgsException($"{path}: {reason}");
            return BindObject(e, type, path);
        }

        private static string Text(JsonElement e, string path)
        {
            if (e.ValueKind != JsonValueKind.String) throw new PortArgsException($"{path} must be a string");
            try { return e.GetString(); }
            catch (InvalidOperationException) { throw new PortArgsException($"{path} is not valid text"); }
        }

        private static object BindEnum(JsonElement e, Type type, string path)
        {
            if (e.ValueKind == JsonValueKind.String)
            {
                var text = Text(e, path);
                foreach (var name in Enum.GetNames(type))
                    if (string.Equals(name, text, StringComparison.OrdinalIgnoreCase)) return Enum.Parse(type, name);
            }
            else if (e.ValueKind == JsonValueKind.Number)
            {
                var value = Enum.ToObject(type, BindNumber(e, Enum.GetUnderlyingType(type), path));
                if (Enum.IsDefined(type, value)) return value;
            }
            throw new PortArgsException($"{path} must be one of {string.Join(", ", Enum.GetNames(type))}");
        }

        private static object BindNumber(JsonElement e, Type type, string path)
        {
            if (e.ValueKind != JsonValueKind.Number) throw new PortArgsException($"{path} must be a number");
            if (type == typeof(double) || type == typeof(float))
            {
                if (!e.TryGetDouble(out double d) || !double.IsFinite(d))
                    throw new PortArgsException($"{path} must be a finite number");
                if (type == typeof(double)) return d;
                float f = (float)d;
                return float.IsFinite(f) ? f : throw new PortArgsException($"{path} must be a finite number");
            }
            if (!e.TryGetDecimal(out decimal m)) throw new PortArgsException($"{path} is out of range");
            if (type == typeof(decimal)) return m;
            if (m != decimal.Truncate(m)) throw new PortArgsException($"{path} must be a whole number");
            try { return Convert.ChangeType(m, type, CultureInfo.InvariantCulture); }
            catch (OverflowException) { throw new PortArgsException($"{path} is out of range for {type.Name}"); }
        }

        private static void NeedArray(JsonElement e, string path)
        {
            if (e.ValueKind != JsonValueKind.Array) throw new PortArgsException($"{path} must be an array");
        }

        private static object BindArray(JsonElement e, Type type, string path)
        {
            NeedArray(e, path);
            var element = type.GetElementType();
            int rank = type.GetArrayRank();
            int rows = e.GetArrayLength();
            if (rank == 1)
            {
                var array = Array.CreateInstance(element, rows);
                int i = 0;
                foreach (var item in e.EnumerateArray()) { array.SetValue(Bind(item, element, $"{path}[{i}]"), i); i++; }
                return array;
            }
            if (rank != 2) throw new PortArgsException($"{path}: arrays of rank {rank} are not supported");
            int columns = 0, row = 0;
            foreach (var line in e.EnumerateArray())
            {
                NeedArray(line, $"{path}[{row}]");
                int length = line.GetArrayLength();
                if (row == 0) columns = length;
                else if (length != columns) throw new PortArgsException($"{path} must be rectangular");
                row++;
            }
            var grid = Array.CreateInstance(element, rows, columns);
            row = 0;
            foreach (var line in e.EnumerateArray())
            {
                int column = 0;
                foreach (var item in line.EnumerateArray())
                {
                    grid.SetValue(Bind(item, element, $"{path}[{row}][{column}]"), row, column);
                    column++;
                }
                row++;
            }
            return grid;
        }

        private static object BindTuple(JsonElement e, Type type, string path)
        {
            NeedArray(e, path);
            var fields = type.GetGenericArguments();
            if (e.GetArrayLength() != fields.Length)
                throw new PortArgsException($"{path} must have {fields.Length} values");
            var values = new object[fields.Length];
            int i = 0;
            foreach (var item in e.EnumerateArray()) { values[i] = Bind(item, fields[i], $"{path}[{i}]"); i++; }
            return Activator.CreateInstance(type, values);
        }

        private static object BindList(JsonElement e, Type element, bool set, string path)
        {
            NeedArray(e, path);
            var list = (IList)Activator.CreateInstance(typeof(List<>).MakeGenericType(element));
            int i = 0;
            foreach (var item in e.EnumerateArray()) { list.Add(Bind(item, element, $"{path}[{i}]")); i++; }
            return set ? Activator.CreateInstance(typeof(HashSet<>).MakeGenericType(element), list) : list;
        }

        private static object BindDictionary(JsonElement e, Type key, Type value, string path)
        {
            if (e.ValueKind != JsonValueKind.Object) throw new PortArgsException($"{path} must be an object");
            var map = (IDictionary)Activator.CreateInstance(typeof(Dictionary<,>).MakeGenericType(key, value));
            foreach (var property in e.EnumerateObject())
            {
                object k = DictionaryKey(property.Name, key, path);
                if (map.Contains(k)) throw new PortArgsException($"{path} names '{property.Name}' twice");
                map.Add(k, Bind(property.Value, value, $"{path}.{property.Name}"));
            }
            return map;
        }

        private static object DictionaryKey(string text, Type key, string path)
        {
            if (key == typeof(string)) return text;
            if (key == typeof(int) && int.TryParse(text, NumberStyles.AllowLeadingSign, CultureInfo.InvariantCulture, out int i))
                return i;
            if (key == typeof(long) && long.TryParse(text, NumberStyles.AllowLeadingSign, CultureInfo.InvariantCulture, out long l))
                return l;
            if (key.IsEnum)
                foreach (var name in Enum.GetNames(key))
                    if (string.Equals(name, text, StringComparison.OrdinalIgnoreCase)) return Enum.Parse(key, name);
            throw new PortArgsException($"{path}: '{text}' is not a valid key");
        }

        private static object BindObject(JsonElement e, Type type, string path)
        {
            var given = ReadObject(e, path);
            var members = PortTypes.Settable(type);
            object target = null;
            bool hasDefault = type.IsValueType || type.GetConstructor(Type.EmptyTypes) != null;
            if (hasDefault && given.Keys.All(members.ContainsKey))
            {
                target = Guarded(path, () => Activator.CreateInstance(type));
            }
            else
            {
                foreach (var ctor in type.GetConstructors().Where(c => c.GetParameters().Length > 0)
                             .OrderByDescending(c => c.GetParameters().Length))
                {
                    var parameters = ctor.GetParameters();
                    if (parameters.Any(p => p.Name == null || (!given.ContainsKey(p.Name) && !p.HasDefaultValue))) continue;
                    if (given.Keys.Any(k => !members.ContainsKey(k)
                            && !parameters.Any(p => string.Equals(p.Name, k, StringComparison.OrdinalIgnoreCase)))) continue;
                    var values = new object[parameters.Length];
                    for (int i = 0; i < parameters.Length; i++)
                        values[i] = given.Remove(parameters[i].Name, out var v)
                            ? Bind(v, parameters[i].ParameterType, $"{path}.{parameters[i].Name}")
                            : DefaultOf(parameters[i]);
                    target = Guarded(path, () => ctor.Invoke(values));
                    break;
                }
                if (target == null) throw new PortArgsException(CannotBuild(given, members, type, hasDefault, path));
            }
            foreach (var pair in given)
            {
                var member = members[pair.Key];
                if (member is PropertyInfo property)
                {
                    var value = Bind(pair.Value, property.PropertyType, $"{path}.{property.Name}");
                    Guarded(path, () => { property.SetValue(target, value); return target; });
                }
                else
                {
                    var field = (FieldInfo)member;
                    field.SetValue(target, Bind(pair.Value, field.FieldType, $"{path}.{field.Name}"));
                }
            }
            return target;
        }

        private static string CannotBuild(Dictionary<string, JsonElement> given, Dictionary<string, MemberInfo> members,
            Type type, bool hasDefault, string path)
        {
            var ctors = type.GetConstructors().Where(c => c.GetParameters().Length > 0).ToList();
            foreach (var name in given.Keys)
                if (!members.ContainsKey(name) && !ctors.Any(c => c.GetParameters()
                        .Any(p => string.Equals(p.Name, name, StringComparison.OrdinalIgnoreCase))))
                    return $"unknown argument '{path}.{name}'";
            var widest = ctors.OrderBy(c => c.GetParameters().Length).FirstOrDefault();
            var missing = widest?.GetParameters().FirstOrDefault(p => !given.ContainsKey(p.Name) && !p.HasDefaultValue);
            return missing != null && !hasDefault
                ? $"missing argument '{path}.{missing.Name}'"
                : $"{path}: these values do not fit any constructor of {type.Name}";
        }

        private static object Guarded(string path, Func<object> action)
        {
            try { return action(); }
            catch (TargetInvocationException ex)
            {
                throw new PortArgsException($"{path}: {ex.GetBaseException().Message}");
            }
        }
    }

    // ---------------------------------------------------------------- types
    internal static class PortTypes
    {
        private static readonly HashSet<Type> Numbers = new HashSet<Type>
        {
            typeof(byte), typeof(sbyte), typeof(short), typeof(ushort), typeof(int), typeof(uint),
            typeof(long), typeof(ulong), typeof(float), typeof(double), typeof(decimal),
        };

        private static readonly HashSet<Type> Lists = new HashSet<Type>
        {
            typeof(List<>), typeof(IList<>), typeof(ICollection<>), typeof(IEnumerable<>),
            typeof(IReadOnlyList<>), typeof(IReadOnlyCollection<>),
        };

        private static readonly HashSet<Type> Sets = new HashSet<Type>
        {
            typeof(HashSet<>), typeof(ISet<>), typeof(IReadOnlySet<>),
        };

        private static readonly HashSet<Type> Dictionaries = new HashSet<Type>
        {
            typeof(Dictionary<,>), typeof(IDictionary<,>), typeof(IReadOnlyDictionary<,>),
        };

        public static bool IsNumber(Type type) => Numbers.Contains(type);

        public static bool IsTuple(Type type) =>
            type.IsValueType && type.IsGenericType && typeof(ITuple).IsAssignableFrom(type)
            && type.GetGenericArguments().Length < 8
            && type.FullName.StartsWith("System.ValueTuple`", StringComparison.Ordinal);

        public static bool TryListElement(Type type, out Type element, out bool set)
        {
            element = null;
            set = false;
            if (!type.IsGenericType) return false;
            var definition = type.GetGenericTypeDefinition();
            set = Sets.Contains(definition);
            if (!set && !Lists.Contains(definition)) return false;
            element = type.GetGenericArguments()[0];
            return true;
        }

        public static bool TryDictionary(Type type, out Type key, out Type value)
        {
            key = value = null;
            if (!type.IsGenericType || !Dictionaries.Contains(type.GetGenericTypeDefinition())) return false;
            key = type.GetGenericArguments()[0];
            value = type.GetGenericArguments()[1];
            return true;
        }

        /// <summary>Why a type cannot be built from a JSON object, or null when it can. Framework
        /// types are never built from caller data.</summary>
        public static string ObjectProblem(Type type)
        {
            if (type.IsInterface || type.IsAbstract) return $"{type.Name} is abstract and cannot be built from JSON";
            if (type.IsPointer || type.IsByRef || type.IsByRefLike || type.ContainsGenericParameters
                || typeof(Delegate).IsAssignableFrom(type))
                return $"{type.Name} cannot be built from JSON";
            if (type == typeof(object) || (type.Namespace ?? "").Split('.')[0] is "System" or "Microsoft")
                return $"{type.Name} is not a supported argument type";
            return null;
        }

        /// <summary>First unsupported type reachable from an argument type, or null.</summary>
        public static string BindProblem(Type type) => BindProblem(type, new HashSet<Type>());

        private static string BindProblem(Type type, HashSet<Type> seen)
        {
            type = Nullable.GetUnderlyingType(type) ?? type;
            if (type.IsEnum || type == typeof(string) || type == typeof(char) || type == typeof(bool)
                || type == typeof(CancellationToken) || IsNumber(type) || !seen.Add(type)) return null;
            if (type.IsArray)
                return type.GetArrayRank() > 2 ? $"{type.Name} has more than two dimensions"
                    : BindProblem(type.GetElementType(), seen);
            if (IsTuple(type)) return type.GetGenericArguments().Select(t => BindProblem(t, seen)).FirstOrDefault(r => r != null);
            if (TryListElement(type, out var element, out _)) return BindProblem(element, seen);
            if (TryDictionary(type, out var key, out var value))
                return key == typeof(string) || key == typeof(int) || key == typeof(long) || key.IsEnum
                    ? BindProblem(value, seen) : $"{key.Name} is not a supported dictionary key";
            return ObjectProblem(type);
        }

        public static Dictionary<string, MemberInfo> Settable(Type type)
        {
            var result = new Dictionary<string, MemberInfo>(StringComparer.OrdinalIgnoreCase);
            foreach (var p in type.GetProperties(BindingFlags.Instance | BindingFlags.Public))
                if (p.GetSetMethod() != null && p.GetIndexParameters().Length == 0) result.TryAdd(p.Name, p);
            foreach (var f in type.GetFields(BindingFlags.Instance | BindingFlags.Public))
                if (!f.IsInitOnly) result.TryAdd(f.Name, f);
            return result;
        }

        private static readonly Regex Arity = new Regex("`[0-9]+", RegexOptions.CultureInvariant);

        /// <summary>Type spelling shared with tools/branch_port/Closure.cs, e.g.
        /// System.Collections.Generic.List&lt;System.Double&gt; or Ns.Outer+Inner[].</summary>
        public static string Canonical(Type type)
        {
            if (type.IsArray)
                return Canonical(type.GetElementType()) + "[" + new string(',', type.GetArrayRank() - 1) + "]";
            var definition = type.IsGenericType ? type.GetGenericTypeDefinition() : type;
            var name = Arity.Replace(definition.FullName ?? definition.Name, "");
            return type.IsGenericType
                ? name + "<" + string.Join(",", type.GetGenericArguments().Select(Canonical)) + ">"
                : name;
        }
    }

    // ---------------------------------------------------------------- result -> JSON
    internal sealed class PortSerializer
    {
        public static readonly JsonWriterOptions Options = new JsonWriterOptions
        {
            Indented = true,
            Encoder = JavaScriptEncoder.UnsafeRelaxedJsonEscaping,
        };

        private readonly Utf8JsonWriter _writer;
        private readonly HashSet<object> _path = new HashSet<object>(ReferenceEqualityComparer.Instance);
        private int _elements;

        public PortSerializer(Utf8JsonWriter writer) { _writer = writer; }

        public void Write(object value, int depth)
        {
            if (++_elements > PortLimits.MaxElements) throw new PortResultException("the result has more than 1,000,000 elements");
            if (_writer.BytesCommitted + _writer.BytesPending > PortLimits.MaxBytes)
                throw new PortResultException("the result is larger than 64 MB");
            if (value == null) { _writer.WriteNullValue(); return; }
            var type = value.GetType();
            if (type.IsEnum) { _writer.WriteStringValue(value.ToString()); return; }
            switch (value)
            {
                case string s: Text(s); return;
                case char c: _writer.WriteStringValue(c.ToString()); return;
                case bool b: _writer.WriteBooleanValue(b); return;
                case double d:
                    if (!double.IsFinite(d)) throw new PortResultException("the result holds a number that is not finite");
                    _writer.WriteNumberValue(d);
                    return;
                case float f:
                    if (!float.IsFinite(f)) throw new PortResultException("the result holds a number that is not finite");
                    _writer.WriteNumberValue(f);
                    return;
                case decimal m: _writer.WriteNumberValue(m); return;
                case ulong u: _writer.WriteNumberValue(u); return;
                case byte or sbyte or short or ushort or int or uint or long:
                    _writer.WriteNumberValue(Convert.ToInt64(value, CultureInfo.InvariantCulture));
                    return;
                case DateTime t: _writer.WriteStringValue(t.ToString("o", CultureInfo.InvariantCulture)); return;
                case DateTimeOffset t: _writer.WriteStringValue(t.ToString("o", CultureInfo.InvariantCulture)); return;
                case TimeSpan t: _writer.WriteStringValue(t.ToString("c", CultureInfo.InvariantCulture)); return;
                case Guid g: _writer.WriteStringValue(g.ToString("D")); return;
                case Delegate or Type or Stream or Task or IntPtr or UIntPtr or MemberInfo or Assembly:
                    throw new PortResultException($"the result holds a {type.Name}, which has no JSON form");
            }
            if (depth >= PortLimits.MaxDepth) throw new PortResultException("the result nests deeper than 32");
            bool tracked = !type.IsValueType;
            if (tracked && !_path.Add(value)) throw new PortResultException($"the result refers back to itself through {type.Name}");
            if (value is ITuple tuple) WriteTuple(tuple, depth);
            else if (value is IDictionary map) WriteDictionary(map, depth);
            else if (value is Array { Rank: 2 } grid) WriteGrid(grid, depth);
            else if (value is IEnumerable items) WriteList(items, depth);
            else WriteObject(value, type, depth);
            if (tracked) _path.Remove(value);
        }

        private void Text(string s)
        {
            // Worst case growth is bounded here, before the writer grows its buffer.
            if (s.Length > PortLimits.MaxBytes) throw new PortResultException("the result is larger than 64 MB");
            _writer.WriteStringValue(s);
        }

        private void WriteTuple(ITuple tuple, int depth)
        {
            _writer.WriteStartArray();
            for (int i = 0; i < tuple.Length; i++) Write(tuple[i], depth + 1);
            _writer.WriteEndArray();
        }

        private void WriteDictionary(IDictionary map, int depth)
        {
            _writer.WriteStartObject();
            foreach (DictionaryEntry entry in map)
            {
                _writer.WritePropertyName(Convert.ToString(entry.Key, CultureInfo.InvariantCulture) ?? "");
                Write(entry.Value, depth + 1);
            }
            _writer.WriteEndObject();
        }

        private void WriteGrid(Array grid, int depth)
        {
            _writer.WriteStartArray();
            for (int row = 0; row < grid.GetLength(0); row++)
            {
                _writer.WriteStartArray();
                for (int column = 0; column < grid.GetLength(1); column++) Write(grid.GetValue(row, column), depth + 2);
                _writer.WriteEndArray();
            }
            _writer.WriteEndArray();
        }

        private void WriteList(IEnumerable items, int depth)
        {
            _writer.WriteStartArray();
            foreach (var item in items) Write(item, depth + 1);
            _writer.WriteEndArray();
        }

        private void WriteObject(object value, Type type, int depth)
        {
            _writer.WriteStartObject();
            foreach (var p in type.GetProperties(BindingFlags.Instance | BindingFlags.Public).OrderBy(p => p.MetadataToken))
            {
                if (p.GetGetMethod() == null || p.GetIndexParameters().Length > 0) continue;
                object item;
                try { item = p.GetValue(value); }
                catch (TargetInvocationException ex)
                {
                    throw new PortResultException($"{type.Name}.{p.Name}: {ex.GetBaseException().Message}");
                }
                _writer.WritePropertyName(p.Name);
                Write(item, depth + 1);
            }
            foreach (var f in type.GetFields(BindingFlags.Instance | BindingFlags.Public).OrderBy(f => f.MetadataToken))
            {
                _writer.WritePropertyName(f.Name);
                Write(f.GetValue(value), depth + 1);
            }
            _writer.WriteEndObject();
        }
    }

    // ---------------------------------------------------------------- one callable method
    /// <summary>A static method, or an instance method on a type with a public parameterless
    /// constructor, resolved and checked once.</summary>
    internal sealed class PortMethod
    {
        private readonly Type _type;
        private readonly MethodInfo _method;
        private readonly ParameterInfo[] _parameters;

        /// <summary>Throws InvalidOperationException when the method cannot be a port.</summary>
        public PortMethod(Type type, string name, IReadOnlyList<string> parameters)
        {
            _type = type;
            var found = type.GetMethods(BindingFlags.Public | BindingFlags.Instance | BindingFlags.Static)
                .Where(m => m.Name == name && m.GetParameters().Select(p => PortTypes.Canonical(p.ParameterType)).SequenceEqual(parameters))
                .ToList();
            if (found.Count != 1)
                throw new InvalidOperationException($"{type.FullName} has no single public method {name}({string.Join(", ", parameters)})");
            _method = found[0];
            _parameters = _method.GetParameters();
            if (_method.IsGenericMethodDefinition || type.ContainsGenericParameters)
                throw new InvalidOperationException($"{name} is generic");
            if (!_method.IsStatic && (type.IsAbstract || (!type.IsValueType && type.GetConstructor(Type.EmptyTypes) == null)))
                throw new InvalidOperationException($"{type.FullName} has no public parameterless constructor");
            if (_method.ReturnType.IsByRef || _method.ReturnType.IsByRefLike || _method.ReturnType.IsPointer
                || (_method.ReturnType.FullName ?? "").StartsWith("System.Threading.Tasks.ValueTask", StringComparison.Ordinal))
                throw new InvalidOperationException($"{name} returns a type that has no JSON form");
            foreach (var p in _parameters)
            {
                var problem = p.ParameterType.IsByRef ? "is ref, in or out" : PortTypes.BindProblem(p.ParameterType);
                if (problem != null) throw new InvalidOperationException($"{name}: argument {p.Name}: {problem}");
            }
        }

        /// <summary>Binds, runs and returns the result object. Exceptions the method throws come
        /// out unwrapped.</summary>
        public object Run(JsonElement args, CancellationToken cancel)
        {
            var values = PortBinder.BindParameters(args, _parameters, cancel);
            try
            {
                object target = _method.IsStatic ? null : Activator.CreateInstance(_type);
                object result = _method.Invoke(target, values);
                if (result is not Task task) return result;
                task.GetAwaiter().GetResult();
                return _method.ReturnType.IsGenericType ? task.GetType().GetProperty("Result")?.GetValue(task) : null;
            }
            catch (TargetInvocationException ex) when (ex.InnerException != null)
            {
                ExceptionDispatchInfo.Capture(ex.InnerException).Throw();
                throw;
            }
        }
    }

    // ---------------------------------------------------------------- bounded call
    /// <summary>One port: runs its method on its own thread under a time limit and returns the
    /// response envelope. Never throws for a failed call.</summary>
    internal sealed class PortCall
    {
        private static int _running;
        private readonly PortMethod _method;
        private readonly TimeSpan _timeout;
        private int _abandoned;

        public PortCall(PortMethod method, double timeoutSeconds)
        {
            _method = method;
            _timeout = TimeSpan.FromSeconds(timeoutSeconds);
        }

        public async Task<(byte[] Body, bool Ok)> InvokeAsync(ReadOnlyMemory<byte> body)
        {
            if (Volatile.Read(ref _abandoned) >= PortLimits.MaxAbandonedPerPort)
                return (Failure("TIMEOUT", $"{PortLimits.MaxAbandonedPerPort} earlier calls are still running past their time limit", false), false);
            if (Interlocked.Increment(ref _running) > PortLimits.MaxRunning)
            {
                Interlocked.Decrement(ref _running);
                return (Failure("BUSY", "too many port calls are running", true), false);
            }
            var cancel = new CancellationTokenSource();
            var done = new TaskCompletionSource<(byte[], bool)>(TaskCreationOptions.RunContinuationsAsynchronously);
            int state = 0; // 0 running, 1 finished, 2 left behind
            var worker = new Thread(() =>
            {
                var answer = Execute(body, cancel.Token);
                if (Interlocked.CompareExchange(ref state, 1, 0) == 2) Interlocked.Decrement(ref _abandoned);
                else Interlocked.Decrement(ref _running);
                done.TrySetResult(answer);
            }, PortLimits.WorkerStackBytes) { IsBackground = true, Name = "leaf-port" };
            try { worker.Start(); }
            catch
            {
                Interlocked.Decrement(ref _running);
                throw;
            }
            using var timer = new CancellationTokenSource();
            var first = await Task.WhenAny(done.Task, Task.Delay(_timeout, timer.Token));
            timer.Cancel();
            if (first == done.Task) return await done.Task;
            Interlocked.Increment(ref _abandoned);
            if (Interlocked.CompareExchange(ref state, 2, 0) == 1)
            {
                Interlocked.Decrement(ref _abandoned);
                return await done.Task;
            }
            // A call left behind counts against its own port only, so one runaway port cannot
            // use up the slots of the others.
            Interlocked.Decrement(ref _running);
            // On a pool thread: callbacks the port registered must not delay or break the answer.
            _ = Task.Run(() => cancel.Cancel());
            return (Failure("TIMEOUT", $"the call ran past {_timeout.TotalSeconds.ToString(CultureInfo.InvariantCulture)} s", false), false);
        }

        private (byte[], bool) Execute(ReadOnlyMemory<byte> body, CancellationToken cancel)
        {
            try
            {
                using var args = PortBinder.Parse(body);
                object result = _method.Run(args.RootElement, cancel);
                var buffer = new ArrayBufferWriter<byte>();
                using (var writer = new Utf8JsonWriter(buffer, PortSerializer.Options))
                {
                    writer.WriteStartObject();
                    writer.WriteBoolean("ok", true);
                    writer.WritePropertyName("result");
                    new PortSerializer(writer).Write(result, 0);
                    writer.WriteNull("artifact");
                    writer.WriteEndObject();
                }
                return (buffer.WrittenSpan.ToArray(), true);
            }
            catch (PortArgsException ex) { return (Failure("INVALID_ARGS", ex.Message, false), false); }
            catch (Exception ex) { return (Failure("MODULE_ERROR", ex.GetBaseException().Message, false), false); }
        }

        public static byte[] Failure(string code, string message, bool retriable)
        {
            var buffer = new ArrayBufferWriter<byte>();
            using (var writer = new Utf8JsonWriter(buffer, PortSerializer.Options))
            {
                writer.WriteStartObject();
                writer.WriteBoolean("ok", false);
                writer.WriteString("error", message);
                writer.WriteString("code", code);
                writer.WriteBoolean("retriable", retriable);
                writer.WriteEndObject();
            }
            return buffer.WrittenSpan.ToArray();
        }
    }

#if !LEAF_PORT_TOOL
    // ---------------------------------------------------------------- registry
    internal sealed class Port
    {
        public string Id;
        public string ManifestJson;
        public Endpoint Endpoint;
    }

    /// <summary>Every port in the embedded ports.json, resolved. A bad entry stops the host at
    /// start, the same way a mis-shaped [Module] does.</summary>
    internal sealed class PortRegistry
    {
        private const string Resource = "leaf.ports.json";
        private static readonly Regex IdShape = new Regex("^[a-z][A-Za-z0-9]*(\\.[a-z][A-Za-z0-9]*)+$", RegexOptions.CultureInvariant);
        private readonly Dictionary<string, Port> _ports = new Dictionary<string, Port>(StringComparer.Ordinal);
        private readonly List<Port> _ordered = new List<Port>();

        public IReadOnlyList<Port> Ports => _ordered;
        public bool TryGet(string id, out Port port) => _ports.TryGetValue(id, out port);

        public static PortRegistry Load()
        {
            var host = typeof(PortRegistry).Assembly;
            using var stream = host.GetManifestResourceStream(Resource)
                ?? throw new InvalidOperationException("ports.json is not embedded in the host");
            using var document = JsonDocument.Parse(stream);
            var registry = new PortRegistry();
            var compiled = CompiledIds(host);
            foreach (var entry in document.RootElement.GetProperty("ports").EnumerateArray())
            {
                string id = entry.GetProperty("id").GetString() ?? "";
                try { registry.Add(id, entry, host, compiled); }
                catch (Exception ex) when (ex is InvalidOperationException or KeyNotFoundException or FormatException)
                {
                    throw new InvalidOperationException($"ports.json entry '{id}': {ex.Message}", ex);
                }
            }
            return registry;
        }

        private void Add(string id, JsonElement entry, Assembly host, HashSet<string> compiled)
        {
            if (!IdShape.IsMatch(id)) throw new InvalidOperationException("the id must look like area.verb");
            if (compiled.Contains(id)) throw new InvalidOperationException("the host already has a module with this id");
            if (_ports.ContainsKey(id)) throw new InvalidOperationException("the id is listed twice");
            double timeout = entry.TryGetProperty("timeoutSeconds", out var t) ? t.GetDouble() : PortLimits.DefaultTimeoutSeconds;
            if (!(timeout > 0.0) || timeout > PortLimits.MaxTimeoutSeconds)
                throw new InvalidOperationException("timeoutSeconds must be above 0 and at most 3600");
            string assembly = entry.TryGetProperty("assembly", out var a) ? a.GetString() : null;
            var type = Resolve(entry.GetProperty("type").GetString(), assembly, host)
                ?? throw new InvalidOperationException("its type is not compiled into the host");
            var parameters = entry.GetProperty("parameters").EnumerateArray().Select(p => p.GetString()).ToList();
            var call = new PortCall(new PortMethod(type, entry.GetProperty("method").GetString(), parameters), timeout);
            var port = new Port
            {
                Id = id,
                ManifestJson = ManifestEntry(id, entry),
                Endpoint = new Endpoint(context => Serve(context, id, call), EndpointMetadataCollection.Empty, "port " + id),
            };
            _ports.Add(id, port);
            _ordered.Add(port);
        }

        // Host types live in this assembly (Linux) or in the core library it references (Windows);
        // an isolated port names its own assembly, which the build put next to the host.
        private static Type Resolve(string name, string assembly, Assembly host)
        {
            if (string.IsNullOrEmpty(name)) return null;
            if (!string.IsNullOrEmpty(assembly))
            {
                if (!assembly.StartsWith("Leaf.Port.", StringComparison.Ordinal))
                    throw new InvalidOperationException("an isolated assembly must be named Leaf.Port.*");
                return Assembly.Load(new AssemblyName(assembly)).GetType(name, false);
            }
            var type = host.GetType(name, false);
            if (type != null) return type;
            foreach (var reference in host.GetReferencedAssemblies())
                if (reference.Name == "LeafSolarDesign.Core") return Assembly.Load(reference).GetType(name, false);
            return null;
        }

        private static HashSet<string> CompiledIds(Assembly host)
        {
            var ids = new HashSet<string>(StringComparer.Ordinal);
            var modules = host.GetType("Modules", false);
            if (modules == null) return ids;
            foreach (var method in modules.GetMethods(BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic))
                foreach (var attribute in method.GetCustomAttributesData())
                    if (attribute.AttributeType.Name == "ModuleAttribute" && attribute.ConstructorArguments.Count > 0
                        && attribute.ConstructorArguments[0].Value is string id) ids.Add(id);
            return ids;
        }

        private static string ManifestEntry(string id, JsonElement entry)
        {
            var buffer = new ArrayBufferWriter<byte>();
            using (var writer = new Utf8JsonWriter(buffer, PortSerializer.Options))
            {
                writer.WriteStartObject();
                writer.WriteString("id", id);
                writer.WriteString("title", entry.GetProperty("title").GetString());
                writer.WriteString("desc", entry.GetProperty("desc").GetString());
                writer.WriteBoolean("auth", false);
                writer.WritePropertyName("inputs");
                entry.GetProperty("inputs").WriteTo(writer);
                writer.WriteEndObject();
            }
            return Encoding.UTF8.GetString(buffer.WrittenSpan);
        }

        private static async Task Serve(HttpContext context, string id, PortCall call)
        {
            var watch = System.Diagnostics.Stopwatch.StartNew();
            bool ok = false;
            byte[] answer;
            try
            {
                var body = await ReadBody(context);
                if (body == null) answer = PortCall.Failure("INVALID_ARGS", "the request is larger than 64 MB", false);
                else (answer, ok) = await call.InvokeAsync(body.Value);
            }
            finally
            {
                ModuleMetrics.Record(id, watch.Elapsed.TotalMilliseconds, !ok);
            }
            context.Response.ContentType = "application/json";
            context.Response.ContentLength = answer.Length;
            await context.Response.Body.WriteAsync(answer);
        }

        // Null when the body passes the limit; at most one byte past it is ever read.
        private static async Task<ReadOnlyMemory<byte>?> ReadBody(HttpContext context)
        {
            var limit = context.Features.Get<IHttpMaxRequestBodySizeFeature>();
            if (limit is { IsReadOnly: false }) limit.MaxRequestBodySize = PortLimits.MaxBytes + 1L;
            if (context.Request.ContentLength > PortLimits.MaxBytes) return null;
            using var memory = new MemoryStream();
            var chunk = new byte[81920];
            int read;
            while ((read = await context.Request.Body.ReadAsync(chunk, context.RequestAborted)) > 0)
            {
                if (memory.Length + read > PortLimits.MaxBytes) return null;
                memory.Write(chunk, 0, read);
            }
            return new ReadOnlyMemory<byte>(memory.GetBuffer(), 0, (int)memory.Length);
        }
    }

    // ---------------------------------------------------------------- wiring
    /// <summary>Runs inside WebApplication.CreateBuilder, so Program.cs needs no port code.</summary>
    public sealed class PortHostingStartup : IHostingStartup
    {
        public void Configure(IWebHostBuilder builder) => builder.ConfigureServices(services =>
        {
            services.AddSingleton(_ => PortRegistry.Load());
            services.AddSingleton<MatcherPolicy, PortMatcherPolicy>();
            services.AddSingleton<IStartupFilter, PortStartupCheck>();
        });
    }

    /// <summary>Loads the registry at start: a bad ports.json fails the boot, not a request.</summary>
    internal sealed class PortStartupCheck : IStartupFilter
    {
        private readonly IServiceProvider _services;
        public PortStartupCheck(IServiceProvider services) { _services = services; }

        public Action<IApplicationBuilder> Configure(Action<IApplicationBuilder> next)
        {
            int count = _services.GetRequiredService<PortRegistry>().Ports.Count;
            Console.WriteLine($"  Ports: {count} registered (ports.json)");
            return next;
        }
    }

    /// <summary>Selects a port's endpoint for POST /invoke?module=port and wraps GET /manifest.
    /// Endpoint selection happens before the host's origin middleware and execution after it, so
    /// a port call passes the same checks as any module.</summary>
    internal sealed class PortMatcherPolicy : MatcherPolicy, IEndpointSelectorPolicy
    {
        private readonly PortRegistry _registry;
        public PortMatcherPolicy(PortRegistry registry) { _registry = registry; }

        public override int Order => int.MaxValue - 100;

        private static string Route(Endpoint endpoint) => (endpoint as RouteEndpoint)?.RoutePattern.RawText;

        public bool AppliesToEndpoints(IReadOnlyList<Endpoint> endpoints) =>
            _registry.Ports.Count > 0 && endpoints.Any(e => Route(e) is "/invoke" or "/manifest");

        public Task ApplyAsync(HttpContext httpContext, CandidateSet candidates)
        {
            for (int i = 0; i < candidates.Count; i++)
            {
                if (!candidates.IsValidCandidate(i)) continue;
                var endpoint = candidates[i].Endpoint;
                var route = Route(endpoint);
                if (route == "/invoke")
                {
                    if (_registry.TryGet(httpContext.Request.Query["module"].ToString(), out var port))
                        candidates.ReplaceEndpoint(i, port.Endpoint, candidates[i].Values);
                }
                else if (route == "/manifest" && endpoint.RequestDelegate is { } inner)
                {
                    candidates.ReplaceEndpoint(i,
                        new Endpoint(context => Manifest(context, inner), endpoint.Metadata, endpoint.DisplayName),
                        candidates[i].Values);
                }
            }
            return Task.CompletedTask;
        }

        private async Task Manifest(HttpContext context, RequestDelegate inner)
        {
            var original = context.Response.Body;
            using var buffer = new MemoryStream();
            context.Response.Body = buffer;
            try { await inner(context); }
            finally { context.Response.Body = original; }
            var bytes = buffer.ToArray();
            if (context.Response.StatusCode == 200) bytes = Append(bytes);
            context.Response.ContentLength = bytes.Length;
            await original.WriteAsync(bytes);
        }

        // Splices text so the bytes of every existing entry stay exactly as the host wrote them.
        private byte[] Append(byte[] manifest)
        {
            var listed = new HashSet<string>(StringComparer.Ordinal);
            try
            {
                using var document = JsonDocument.Parse(manifest);
                foreach (var entry in document.RootElement.EnumerateArray())
                    if (entry.TryGetProperty("id", out var id) && id.ValueKind == JsonValueKind.String) listed.Add(id.GetString());
            }
            catch (Exception ex) when (ex is JsonException or InvalidOperationException) { return manifest; }
            var text = new StringBuilder(Encoding.UTF8.GetString(manifest).TrimEnd());
            text.Length -= 1; // the closing bracket
            while (text.Length > 0 && char.IsWhiteSpace(text[text.Length - 1])) text.Length -= 1;
            bool first = listed.Count == 0;
            foreach (var port in _registry.Ports)
            {
                if (listed.Contains(port.Id)) continue;
                text.Append(first ? "\n" : ",\n").Append(port.ManifestJson);
                first = false;
            }
            return Encoding.UTF8.GetBytes(text.Append("\n]").ToString());
        }
    }
#endif
}
