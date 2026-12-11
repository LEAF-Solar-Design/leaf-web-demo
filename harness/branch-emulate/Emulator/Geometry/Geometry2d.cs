// Stand-ins for the 2D value types of Autodesk.AutoCAD.Geometry that Branch uses.
// Semantics follow the published AutoCAD .NET reference. Where the reference leaves a
// case open the stand-in throws instead of guessing. See Tolerance.cs for the scope rule.
using System;
using System.Globalization;

namespace Autodesk.AutoCAD.Geometry
{
    public struct Point2d : IEquatable<Point2d>
    {
        public Point2d(double x, double y) { X = x; Y = y; }

        public Point2d(double[] xy)
        {
            if (xy == null) throw new ArgumentNullException(nameof(xy));
            if (xy.Length != 2) throw new ArgumentException("two values are required", nameof(xy));
            X = xy[0];
            Y = xy[1];
        }

        public double X { get; }
        public double Y { get; }

        public static Point2d Origin => new Point2d(0.0, 0.0);

        public double this[int index] =>
            index == 0 ? X : index == 1 ? Y : throw new ArgumentOutOfRangeException(nameof(index));

        public double GetDistanceTo(Point2d point) => (point - this).Length;
        public Vector2d GetVectorTo(Point2d point) => point - this;
        public Vector2d GetAsVector() => new Vector2d(X, Y);
        public Point2d Add(Vector2d vector) => this + vector;
        public Point2d Subtract(Vector2d vector) => this - vector;
        public Point2d MultiplyBy(double value) => new Point2d(X * value, Y * value);
        public Point2d DivideBy(double value) => new Point2d(X / value, Y / value);
        public Point2d TransformBy(Matrix2d leftSide) => leftSide * this;
        public Point2d RotateBy(double angle, Point2d origin) => Matrix2d.Rotation(angle, origin) * this;
        public double[] ToArray() => new[] { X, Y };

        public bool IsEqualTo(Point2d other) => IsEqualTo(other, Tolerance.Global);
        public bool IsEqualTo(Point2d other, Tolerance tolerance) =>
            GetDistanceTo(other) <= tolerance.EqualPoint;

        public bool Equals(Point2d other) => IsEqualTo(other);
        public override bool Equals(object obj) => obj is Point2d other && IsEqualTo(other);
        // Tolerance equality has no finer consistent hash: equal points must share a bucket.
        public override int GetHashCode() => 0;
        public override string ToString() => string.Format(CultureInfo.CurrentCulture, "({0},{1})", X, Y);

        public static bool operator ==(Point2d a, Point2d b) => a.IsEqualTo(b);
        public static bool operator !=(Point2d a, Point2d b) => !a.IsEqualTo(b);
        public static Point2d operator +(Point2d a, Vector2d v) => new Point2d(a.X + v.X, a.Y + v.Y);
        public static Point2d operator -(Point2d a, Vector2d v) => new Point2d(a.X - v.X, a.Y - v.Y);
        public static Vector2d operator -(Point2d a, Point2d b) => new Vector2d(a.X - b.X, a.Y - b.Y);
        public static Point2d operator *(Point2d a, double value) => a.MultiplyBy(value);
        public static Point2d operator *(double value, Point2d a) => a.MultiplyBy(value);
        public static Point2d operator /(Point2d a, double value) => a.DivideBy(value);
        public static Point2d operator *(Matrix2d m, Point2d p) =>
            new Point2d(m[0, 0] * p.X + m[0, 1] * p.Y + m[0, 2], m[1, 0] * p.X + m[1, 1] * p.Y + m[1, 2]);
    }

    public struct Vector2d : IEquatable<Vector2d>
    {
        public Vector2d(double x, double y) { X = x; Y = y; }

        public Vector2d(double[] xy)
        {
            if (xy == null) throw new ArgumentNullException(nameof(xy));
            if (xy.Length != 2) throw new ArgumentException("two values are required", nameof(xy));
            X = xy[0];
            Y = xy[1];
        }

        public double X { get; }
        public double Y { get; }

        public static Vector2d XAxis => new Vector2d(1.0, 0.0);
        public static Vector2d YAxis => new Vector2d(0.0, 1.0);

        public double this[int index] =>
            index == 0 ? X : index == 1 ? Y : throw new ArgumentOutOfRangeException(nameof(index));

        public double Length => Math.Sqrt(X * X + Y * Y);
        public double LengthSqrd => X * X + Y * Y;

        /// <summary>Angle from the X axis, counter-clockwise, in [0, 2 pi).</summary>
        public double Angle
        {
            get
            {
                double angle = Math.Atan2(Y, X);
                return angle < 0.0 ? angle + 2.0 * Math.PI : angle;
            }
        }

        public double DotProduct(Vector2d v) => X * v.X + Y * v.Y;
        public Vector2d GetNormal() => GetNormal(Tolerance.Global);

        public Vector2d GetNormal(Tolerance tolerance)
        {
            double length = Length;
            if (length <= tolerance.EqualVector)
                throw new InvalidOperationException("a zero-length vector has no normal");
            return new Vector2d(X / length, Y / length);
        }

        public Vector2d GetPerpendicularVector() => new Vector2d(-Y, X);

        /// <summary>Unsigned angle between the vectors, in [0, pi].</summary>
        public double GetAngleTo(Vector2d v) => Math.Atan2(Math.Abs(X * v.Y - Y * v.X), DotProduct(v));

        public Vector2d Add(Vector2d v) => this + v;
        public Vector2d Subtract(Vector2d v) => this - v;
        public Vector2d MultiplyBy(double value) => new Vector2d(X * value, Y * value);
        public Vector2d DivideBy(double value) => new Vector2d(X / value, Y / value);
        public Vector2d Negate() => new Vector2d(-X, -Y);
        public Vector2d RotateBy(double angle)
        {
            double c = Math.Cos(angle), s = Math.Sin(angle);
            return new Vector2d(X * c - Y * s, X * s + Y * c);
        }

        public Vector2d TransformBy(Matrix2d leftSide) => leftSide * this;
        public double[] ToArray() => new[] { X, Y };

        public bool IsZeroLength() => IsZeroLength(Tolerance.Global);
        public bool IsZeroLength(Tolerance tolerance) => Length <= tolerance.EqualVector;
        public bool IsParallelTo(Vector2d v) => IsParallelTo(v, Tolerance.Global);
        public bool IsParallelTo(Vector2d v, Tolerance tolerance)
        {
            if (IsZeroLength(tolerance) || v.IsZeroLength(tolerance)) return false;
            Vector2d a = GetNormal(tolerance), b = v.GetNormal(tolerance);
            return (a - b).Length <= tolerance.EqualVector || (a + b).Length <= tolerance.EqualVector;
        }

        public bool IsCodirectionalTo(Vector2d v) => IsCodirectionalTo(v, Tolerance.Global);
        public bool IsCodirectionalTo(Vector2d v, Tolerance tolerance)
        {
            if (IsZeroLength(tolerance) || v.IsZeroLength(tolerance)) return false;
            return (GetNormal(tolerance) - v.GetNormal(tolerance)).Length <= tolerance.EqualVector;
        }

        public bool IsPerpendicularTo(Vector2d v) => IsPerpendicularTo(v, Tolerance.Global);
        public bool IsPerpendicularTo(Vector2d v, Tolerance tolerance)
        {
            if (IsZeroLength(tolerance) || v.IsZeroLength(tolerance)) return false;
            return Math.Abs(GetNormal(tolerance).DotProduct(v.GetNormal(tolerance))) <= tolerance.EqualVector;
        }

        public bool IsEqualTo(Vector2d other) => IsEqualTo(other, Tolerance.Global);
        public bool IsEqualTo(Vector2d other, Tolerance tolerance) =>
            (this - other).Length <= tolerance.EqualVector;

        public bool Equals(Vector2d other) => IsEqualTo(other);
        public override bool Equals(object obj) => obj is Vector2d other && IsEqualTo(other);
        public override int GetHashCode() => 0;
        public override string ToString() => string.Format(CultureInfo.CurrentCulture, "({0},{1})", X, Y);

        public static bool operator ==(Vector2d a, Vector2d b) => a.IsEqualTo(b);
        public static bool operator !=(Vector2d a, Vector2d b) => !a.IsEqualTo(b);
        public static Vector2d operator +(Vector2d a, Vector2d b) => new Vector2d(a.X + b.X, a.Y + b.Y);
        public static Vector2d operator -(Vector2d a, Vector2d b) => new Vector2d(a.X - b.X, a.Y - b.Y);
        public static Vector2d operator -(Vector2d a) => a.Negate();
        public static Vector2d operator *(Vector2d a, double value) => a.MultiplyBy(value);
        public static Vector2d operator *(double value, Vector2d a) => a.MultiplyBy(value);
        public static Vector2d operator /(Vector2d a, double value) => a.DivideBy(value);
        public static Vector2d operator *(Matrix2d m, Vector2d v) =>
            new Vector2d(m[0, 0] * v.X + m[0, 1] * v.Y, m[1, 0] * v.X + m[1, 1] * v.Y);
    }

    /// <summary>3 x 3 affine matrix, row major; the bottom row is always 0, 0, 1.</summary>
    public struct Matrix2d : IEquatable<Matrix2d>
    {
        private readonly double _a, _b, _c, _d, _e, _f;

        private Matrix2d(double a, double b, double c, double d, double e, double f)
        {
            _a = a; _b = b; _c = c; _d = d; _e = e; _f = f;
        }

        public Matrix2d(double[] data)
        {
            if (data == null) throw new ArgumentNullException(nameof(data));
            if (data.Length != 9) throw new ArgumentException("nine values are required", nameof(data));
            if (data[6] != 0.0 || data[7] != 0.0 || data[8] != 1.0)
                throw new ArgumentException("only affine matrices are supported", nameof(data));
            _a = data[0]; _b = data[1]; _c = data[2]; _d = data[3]; _e = data[4]; _f = data[5];
        }

        public static Matrix2d Identity => new Matrix2d(1, 0, 0, 0, 1, 0);
        public static Matrix2d Displacement(Vector2d vector) => new Matrix2d(1, 0, vector.X, 0, 1, vector.Y);

        public static Matrix2d Rotation(double angle, Point2d center)
        {
            double c = Math.Cos(angle), s = Math.Sin(angle);
            return new Matrix2d(c, -s, center.X - c * center.X + s * center.Y,
                                s, c, center.Y - s * center.X - c * center.Y);
        }

        public static Matrix2d Scaling(double scaleAll, Point2d center) =>
            new Matrix2d(scaleAll, 0, center.X * (1.0 - scaleAll), 0, scaleAll, center.Y * (1.0 - scaleAll));

        public double this[int row, int column]
        {
            get
            {
                switch (row * 3 + column)
                {
                    case 0: return _a;
                    case 1: return _b;
                    case 2: return _c;
                    case 3: return _d;
                    case 4: return _e;
                    case 5: return _f;
                    case 6: return 0.0;
                    case 7: return 0.0;
                    case 8: return 1.0;
                    default: throw new ArgumentOutOfRangeException(nameof(row));
                }
            }
        }

        public Vector2d Translation => new Vector2d(_c, _f);
        public double GetDeterminant() => _a * _e - _b * _d;

        public Matrix2d Inverse()
        {
            double det = GetDeterminant();
            if (det == 0.0 || double.IsNaN(det)) throw new InvalidOperationException("the matrix is singular");
            double a = _e / det, b = -_b / det, d = -_d / det, e = _a / det;
            return new Matrix2d(a, b, -(a * _c + b * _f), d, e, -(d * _c + e * _f));
        }

        public Matrix2d PreMultiplyBy(Matrix2d leftSide) => leftSide * this;
        public Matrix2d PostMultiplyBy(Matrix2d rightSide) => this * rightSide;
        public double[] ToArray() => new[] { _a, _b, _c, _d, _e, _f, 0.0, 0.0, 1.0 };

        public bool IsEqualTo(Matrix2d other) => IsEqualTo(other, Tolerance.Global);
        public bool IsEqualTo(Matrix2d other, Tolerance tolerance)
        {
            double t = tolerance.EqualVector;
            return Math.Abs(_a - other._a) <= t && Math.Abs(_b - other._b) <= t && Math.Abs(_c - other._c) <= t
                && Math.Abs(_d - other._d) <= t && Math.Abs(_e - other._e) <= t && Math.Abs(_f - other._f) <= t;
        }

        public bool Equals(Matrix2d other) => IsEqualTo(other);
        public override bool Equals(object obj) => obj is Matrix2d other && IsEqualTo(other);
        public override int GetHashCode() => 0;

        public static bool operator ==(Matrix2d a, Matrix2d b) => a.IsEqualTo(b);
        public static bool operator !=(Matrix2d a, Matrix2d b) => !a.IsEqualTo(b);
        public static Matrix2d operator *(Matrix2d l, Matrix2d r) => new Matrix2d(
            l._a * r._a + l._b * r._d, l._a * r._b + l._b * r._e, l._a * r._c + l._b * r._f + l._c,
            l._d * r._a + l._e * r._d, l._d * r._b + l._e * r._e, l._d * r._c + l._e * r._f + l._f);
    }

    /// <summary>A bounded line. Dispose is a no-op: there is no native object behind it.</summary>
    public sealed class LineSegment2d : IDisposable
    {
        public LineSegment2d() : this(Point2d.Origin, new Point2d(1.0, 0.0)) { }
        public LineSegment2d(Point2d point1, Point2d point2) { StartPoint = point1; EndPoint = point2; }
        public LineSegment2d(Point2d point, Vector2d vector) : this(point, point + vector) { }

        public Point2d StartPoint { get; private set; }
        public Point2d EndPoint { get; private set; }
        public Point2d MidPoint => new Point2d((StartPoint.X + EndPoint.X) / 2.0, (StartPoint.Y + EndPoint.Y) / 2.0);
        public double Length => StartPoint.GetDistanceTo(EndPoint);
        public Vector2d Direction => (EndPoint - StartPoint).GetNormal();

        public void Set(Point2d point1, Point2d point2) { StartPoint = point1; EndPoint = point2; }

        public LineSegment2d TransformBy(Matrix2d matrix)
        {
            StartPoint = matrix * StartPoint;
            EndPoint = matrix * EndPoint;
            return this;
        }

        public double GetDistanceTo(Point2d point)
        {
            Vector2d d = EndPoint - StartPoint;
            double lengthSquared = d.LengthSqrd;
            if (lengthSquared == 0.0) return StartPoint.GetDistanceTo(point);
            double t = Math.Max(0.0, Math.Min(1.0, (point - StartPoint).DotProduct(d) / lengthSquared));
            return (StartPoint + d * t).GetDistanceTo(point);
        }

        public bool IsOn(Point2d point) => IsOn(point, Tolerance.Global);
        public bool IsOn(Point2d point, Tolerance tolerance) => GetDistanceTo(point) <= tolerance.EqualPoint;

        public bool IsParallelTo(LineSegment2d line) => IsParallelTo(line, Tolerance.Global);
        public bool IsParallelTo(LineSegment2d line, Tolerance tolerance)
        {
            if (line == null) throw new ArgumentNullException(nameof(line));
            return (EndPoint - StartPoint).IsParallelTo(line.EndPoint - line.StartPoint, tolerance);
        }

        public bool IsPerpendicularTo(LineSegment2d line) => IsPerpendicularTo(line, Tolerance.Global);
        public bool IsPerpendicularTo(LineSegment2d line, Tolerance tolerance)
        {
            if (line == null) throw new ArgumentNullException(nameof(line));
            return (EndPoint - StartPoint).IsPerpendicularTo(line.EndPoint - line.StartPoint, tolerance);
        }

        /// <summary>The crossing point in a one-element array, or null when the segments do not
        /// cross or are parallel (including overlapping ones).</summary>
        public Point2d[] IntersectWith(LineSegment2d line) => IntersectWith(line, Tolerance.Global);

        public Point2d[] IntersectWith(LineSegment2d line, Tolerance tolerance)
        {
            if (line == null) throw new ArgumentNullException(nameof(line));
            Vector2d a = EndPoint - StartPoint, b = line.EndPoint - line.StartPoint;
            if (a.IsZeroLength(tolerance) || b.IsZeroLength(tolerance) || a.IsParallelTo(b, tolerance)) return null;
            double cross = a.X * b.Y - a.Y * b.X;
            if (cross == 0.0) return null;
            Vector2d between = line.StartPoint - StartPoint;
            double t = (between.X * b.Y - between.Y * b.X) / cross;
            Point2d hit = StartPoint + a * t;
            return IsOn(hit, tolerance) && line.IsOn(hit, tolerance) ? new[] { hit } : null;
        }

        public void Dispose() { }
    }

    /// <summary>Axis-aligned box. The box must be built from two points: what AutoCAD does with a
    /// default-constructed box is not documented, so reading one throws.</summary>
    public struct Extents2d
    {
        private readonly bool _set;
        private Point2d _min, _max;

        public Extents2d(Point2d min, Point2d max)
        {
            if (!(min.X <= max.X) || !(min.Y <= max.Y))
                throw new ArgumentException("the minimum point must not exceed the maximum point");
            _min = min; _max = max; _set = true;
        }

        public Extents2d(double minX, double minY, double maxX, double maxY)
            : this(new Point2d(minX, minY), new Point2d(maxX, maxY)) { }

        public Point2d MinPoint { get { Check(); return _min; } }
        public Point2d MaxPoint { get { Check(); return _max; } }

        public void AddPoint(Point2d point)
        {
            Check();
            _min = new Point2d(Math.Min(_min.X, point.X), Math.Min(_min.Y, point.Y));
            _max = new Point2d(Math.Max(_max.X, point.X), Math.Max(_max.Y, point.Y));
        }

        public void AddExtents(Extents2d extents) { AddPoint(extents.MinPoint); AddPoint(extents.MaxPoint); }

        private void Check()
        {
            if (!_set) throw new InvalidOperationException("build Extents2d from two points before using it");
        }
    }
}
