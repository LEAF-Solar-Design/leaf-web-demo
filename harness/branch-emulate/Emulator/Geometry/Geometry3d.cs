// Adapted from utility-estimation cshost/Ports/Geometry/Geometry3d.cs.
// Vector3d and Matrix3d are partial; Geometry.Extents3d is omitted to keep DatabaseServices.Extents3d unambiguous.
// Stand-ins for the 3D value types of Autodesk.AutoCAD.Geometry that Branch uses.
// See Geometry2d.cs and Tolerance.cs for the scope rule.
using System;
using System.Globalization;

namespace Autodesk.AutoCAD.Geometry
{
    public struct Point3d : IEquatable<Point3d>
    {
        public Point3d(double x, double y, double z) { X = x; Y = y; Z = z; }

        public Point3d(double[] xyz)
        {
            if (xyz == null) throw new ArgumentNullException(nameof(xyz));
            if (xyz.Length != 3) throw new ArgumentException("three values are required", nameof(xyz));
            X = xyz[0];
            Y = xyz[1];
            Z = xyz[2];
        }

        public double X { get; }
        public double Y { get; }
        public double Z { get; }

        public static Point3d Origin => new Point3d(0.0, 0.0, 0.0);

        public double this[int index] =>
            index == 0 ? X : index == 1 ? Y : index == 2 ? Z
                : throw new ArgumentOutOfRangeException(nameof(index));

        public double DistanceTo(Point3d point) => (point - this).Length;
        public Vector3d GetVectorTo(Point3d point) => point - this;
        public Vector3d GetAsVector() => new Vector3d(X, Y, Z);
        public Point3d Add(Vector3d vector) => this + vector;
        public Point3d Subtract(Vector3d vector) => this - vector;
        public Point3d MultiplyBy(double value) => new Point3d(X * value, Y * value, Z * value);
        public Point3d DivideBy(double value) => new Point3d(X / value, Y / value, Z / value);
        public Point3d TransformBy(Matrix3d leftSide) => leftSide * this;
        public Point3d RotateBy(double angle, Vector3d axis, Point3d center) =>
            Matrix3d.Rotation(angle, axis, center) * this;
        public double[] ToArray() => new[] { X, Y, Z };

        public bool IsEqualTo(Point3d other) => IsEqualTo(other, Tolerance.Global);
        public bool IsEqualTo(Point3d other, Tolerance tolerance) => DistanceTo(other) <= tolerance.EqualPoint;

        public bool Equals(Point3d other) => IsEqualTo(other);
        public override bool Equals(object obj) => obj is Point3d other && IsEqualTo(other);
        public override int GetHashCode() => 0;
        public override string ToString() =>
            string.Format(CultureInfo.CurrentCulture, "({0},{1},{2})", X, Y, Z);

        public static bool operator ==(Point3d a, Point3d b) => a.IsEqualTo(b);
        public static bool operator !=(Point3d a, Point3d b) => !a.IsEqualTo(b);
        public static Point3d operator +(Point3d a, Vector3d v) => new Point3d(a.X + v.X, a.Y + v.Y, a.Z + v.Z);
        public static Point3d operator -(Point3d a, Vector3d v) => new Point3d(a.X - v.X, a.Y - v.Y, a.Z - v.Z);
        public static Vector3d operator -(Point3d a, Point3d b) => new Vector3d(a.X - b.X, a.Y - b.Y, a.Z - b.Z);
        public static Point3d operator *(Point3d a, double value) => a.MultiplyBy(value);
        public static Point3d operator *(double value, Point3d a) => a.MultiplyBy(value);
        public static Point3d operator /(Point3d a, double value) => a.DivideBy(value);
        public static Point3d operator *(Matrix3d m, Point3d p) => new Point3d(
            m[0, 0] * p.X + m[0, 1] * p.Y + m[0, 2] * p.Z + m[0, 3],
            m[1, 0] * p.X + m[1, 1] * p.Y + m[1, 2] * p.Z + m[1, 3],
            m[2, 0] * p.X + m[2, 1] * p.Y + m[2, 2] * p.Z + m[2, 3]);
    }

    public partial struct Vector3d : IEquatable<Vector3d>
    {
        public Vector3d(double x, double y, double z) { X = x; Y = y; Z = z; }

        public Vector3d(double[] xyz)
        {
            if (xyz == null) throw new ArgumentNullException(nameof(xyz));
            if (xyz.Length != 3) throw new ArgumentException("three values are required", nameof(xyz));
            X = xyz[0];
            Y = xyz[1];
            Z = xyz[2];
        }

        public double X { get; }
        public double Y { get; }
        public double Z { get; }

        public static Vector3d XAxis => new Vector3d(1.0, 0.0, 0.0);
        public static Vector3d YAxis => new Vector3d(0.0, 1.0, 0.0);
        public static Vector3d ZAxis => new Vector3d(0.0, 0.0, 1.0);

        public double this[int index] =>
            index == 0 ? X : index == 1 ? Y : index == 2 ? Z
                : throw new ArgumentOutOfRangeException(nameof(index));

        public double Length => Math.Sqrt(LengthSqrd);
        public double LengthSqrd => X * X + Y * Y + Z * Z;

        public double DotProduct(Vector3d v) => X * v.X + Y * v.Y + Z * v.Z;
        public Vector3d CrossProduct(Vector3d v) =>
            new Vector3d(Y * v.Z - Z * v.Y, Z * v.X - X * v.Z, X * v.Y - Y * v.X);

        public Vector3d GetNormal() => GetNormal(Tolerance.Global);
        public Vector3d GetNormal(Tolerance tolerance)
        {
            double length = Length;
            if (length <= tolerance.EqualVector)
                throw new InvalidOperationException("a zero-length vector has no normal");
            return new Vector3d(X / length, Y / length, Z / length);
        }

        /// <summary>Unsigned angle between the vectors, in [0, pi].</summary>
        public double GetAngleTo(Vector3d v) => Math.Atan2(CrossProduct(v).Length, DotProduct(v));

        /// <summary>Angle to the vector seen from the reference vector, in [0, 2 pi).</summary>
        public double GetAngleTo(Vector3d v, Vector3d referenceVector)
        {
            double angle = GetAngleTo(v);
            if (CrossProduct(v).DotProduct(referenceVector) >= 0.0) return angle;
            return 2.0 * Math.PI - angle;
        }

        public Vector3d Add(Vector3d v) => this + v;
        public Vector3d Subtract(Vector3d v) => this - v;
        public Vector3d MultiplyBy(double value) => new Vector3d(X * value, Y * value, Z * value);
        public Vector3d DivideBy(double value) => new Vector3d(X / value, Y / value, Z / value);
        public Vector3d Negate() => new Vector3d(-X, -Y, -Z);
        public Vector3d RotateBy(double angle, Vector3d axis) =>
            Matrix3d.Rotation(angle, axis, Point3d.Origin) * this;
        public Vector3d TransformBy(Matrix3d leftSide) => leftSide * this;
        public double[] ToArray() => new[] { X, Y, Z };

        public bool IsZeroLength() => IsZeroLength(Tolerance.Global);
        public bool IsZeroLength(Tolerance tolerance) => Length <= tolerance.EqualVector;
        public bool IsParallelTo(Vector3d v) => IsParallelTo(v, Tolerance.Global);
        public bool IsParallelTo(Vector3d v, Tolerance tolerance)
        {
            if (IsZeroLength(tolerance) || v.IsZeroLength(tolerance)) return false;
            Vector3d a = GetNormal(tolerance), b = v.GetNormal(tolerance);
            return (a - b).Length <= tolerance.EqualVector || (a + b).Length <= tolerance.EqualVector;
        }

        public bool IsCodirectionalTo(Vector3d v) => IsCodirectionalTo(v, Tolerance.Global);
        public bool IsCodirectionalTo(Vector3d v, Tolerance tolerance)
        {
            if (IsZeroLength(tolerance) || v.IsZeroLength(tolerance)) return false;
            return (GetNormal(tolerance) - v.GetNormal(tolerance)).Length <= tolerance.EqualVector;
        }

        public bool IsPerpendicularTo(Vector3d v) => IsPerpendicularTo(v, Tolerance.Global);
        public bool IsPerpendicularTo(Vector3d v, Tolerance tolerance)
        {
            if (IsZeroLength(tolerance) || v.IsZeroLength(tolerance)) return false;
            return Math.Abs(GetNormal(tolerance).DotProduct(v.GetNormal(tolerance))) <= tolerance.EqualVector;
        }

        public bool IsEqualTo(Vector3d other) => IsEqualTo(other, Tolerance.Global);
        public bool IsEqualTo(Vector3d other, Tolerance tolerance) =>
            (this - other).Length <= tolerance.EqualVector;

        public bool Equals(Vector3d other) => IsEqualTo(other);
        public override bool Equals(object obj) => obj is Vector3d other && IsEqualTo(other);
        public override int GetHashCode() => 0;
        public override string ToString() =>
            string.Format(CultureInfo.CurrentCulture, "({0},{1},{2})", X, Y, Z);

        public static bool operator ==(Vector3d a, Vector3d b) => a.IsEqualTo(b);
        public static bool operator !=(Vector3d a, Vector3d b) => !a.IsEqualTo(b);
        public static Vector3d operator +(Vector3d a, Vector3d b) => new Vector3d(a.X + b.X, a.Y + b.Y, a.Z + b.Z);
        public static Vector3d operator -(Vector3d a, Vector3d b) => new Vector3d(a.X - b.X, a.Y - b.Y, a.Z - b.Z);
        public static Vector3d operator -(Vector3d a) => a.Negate();
        public static Vector3d operator *(Vector3d a, double value) => a.MultiplyBy(value);
        public static Vector3d operator *(double value, Vector3d a) => a.MultiplyBy(value);
        public static Vector3d operator /(Vector3d a, double value) => a.DivideBy(value);
        public static Vector3d operator *(Matrix3d m, Vector3d v) => new Vector3d(
            m[0, 0] * v.X + m[0, 1] * v.Y + m[0, 2] * v.Z,
            m[1, 0] * v.X + m[1, 1] * v.Y + m[1, 2] * v.Z,
            m[2, 0] * v.X + m[2, 1] * v.Y + m[2, 2] * v.Z);
    }

    /// <summary>4 x 4 affine matrix, row major; the bottom row is always 0, 0, 0, 1.</summary>
    public partial struct Matrix3d : IEquatable<Matrix3d>
    {
        // Column vectors of the linear part plus the translation. No allocation per matrix.
        private readonly Vector3d _x, _y, _z, _t;

        private Matrix3d(Vector3d x, Vector3d y, Vector3d z, Vector3d t) { _x = x; _y = y; _z = z; _t = t; }

        public Matrix3d(double[] data)
        {
            if (data == null) throw new ArgumentNullException(nameof(data));
            if (data.Length != 16) throw new ArgumentException("sixteen values are required", nameof(data));
            if (data[12] != 0.0 || data[13] != 0.0 || data[14] != 0.0 || data[15] != 1.0)
                throw new ArgumentException("only affine matrices are supported", nameof(data));
            _x = new Vector3d(data[0], data[4], data[8]);
            _y = new Vector3d(data[1], data[5], data[9]);
            _z = new Vector3d(data[2], data[6], data[10]);
            _t = new Vector3d(data[3], data[7], data[11]);
        }

        public static Matrix3d Identity =>
            new Matrix3d(Vector3d.XAxis, Vector3d.YAxis, Vector3d.ZAxis, new Vector3d(0, 0, 0));

        public static Matrix3d Displacement(Vector3d vector) =>
            new Matrix3d(Vector3d.XAxis, Vector3d.YAxis, Vector3d.ZAxis, vector);

        public static Matrix3d Scaling(double scaleAll, Point3d center) =>
            new Matrix3d(Vector3d.XAxis * scaleAll, Vector3d.YAxis * scaleAll, Vector3d.ZAxis * scaleAll,
                         center.GetAsVector() * (1.0 - scaleAll));

        /// <summary>Right-handed rotation about an axis through the center point.</summary>
        public static Matrix3d Rotation(double angle, Vector3d axis, Point3d center)
        {
            Vector3d u = axis.GetNormal();
            double c = Math.Cos(angle), s = Math.Sin(angle), k = 1.0 - c;
            var x = new Vector3d(c + u.X * u.X * k, u.Y * u.X * k + u.Z * s, u.Z * u.X * k - u.Y * s);
            var y = new Vector3d(u.X * u.Y * k - u.Z * s, c + u.Y * u.Y * k, u.Z * u.Y * k + u.X * s);
            var z = new Vector3d(u.X * u.Z * k + u.Y * s, u.Y * u.Z * k - u.X * s, c + u.Z * u.Z * k);
            var linear = new Matrix3d(x, y, z, new Vector3d(0, 0, 0));
            return new Matrix3d(x, y, z, center.GetAsVector() - linear * center.GetAsVector());
        }

        /// <summary>Maps the first coordinate system onto the second.</summary>
        public static Matrix3d AlignCoordinateSystem(
            Point3d fromOrigin, Vector3d fromXAxis, Vector3d fromYAxis, Vector3d fromZAxis,
            Point3d toOrigin, Vector3d toXAxis, Vector3d toYAxis, Vector3d toZAxis)
        {
            var from = new Matrix3d(fromXAxis, fromYAxis, fromZAxis, fromOrigin.GetAsVector());
            var to = new Matrix3d(toXAxis, toYAxis, toZAxis, toOrigin.GetAsVector());
            return to * from.Inverse();
        }

        /// <summary>Plane (OCS) to world, by the arbitrary axis rule: a normal within 1/64 of the
        /// world Z axis takes world Y as the helper axis, any other normal takes world Z.</summary>
        public static Matrix3d PlaneToWorld(Vector3d normal)
        {
            Vector3d n = normal.GetNormal();
            const double limit = 1.0 / 64.0;
            Vector3d helper = Math.Abs(n.X) < limit && Math.Abs(n.Y) < limit ? Vector3d.YAxis : Vector3d.ZAxis;
            Vector3d ax = helper.CrossProduct(n).GetNormal();
            Vector3d ay = n.CrossProduct(ax).GetNormal();
            return new Matrix3d(ax, ay, n, new Vector3d(0, 0, 0));
        }

        /// <summary>World to plane (OCS): the inverse of PlaneToWorld for the same normal.</summary>
        public static Matrix3d WorldToPlane(Vector3d normal) => PlaneToWorld(normal).Inverse();

        public double this[int row, int column]
        {
            get
            {
                if (row < 0 || row > 3) throw new ArgumentOutOfRangeException(nameof(row));
                if (column < 0 || column > 3) throw new ArgumentOutOfRangeException(nameof(column));
                if (row == 3) return column == 3 ? 1.0 : 0.0;
                Vector3d v = column == 0 ? _x : column == 1 ? _y : column == 2 ? _z : _t;
                return row == 0 ? v.X : row == 1 ? v.Y : v.Z;
            }
        }

        public Vector3d Translation => _t;
        public double GetDeterminant() => _x.DotProduct(_y.CrossProduct(_z));

        public Matrix3d Inverse()
        {
            double det = GetDeterminant();
            if (det == 0.0 || double.IsNaN(det)) throw new InvalidOperationException("the matrix is singular");
            Vector3d r0 = _y.CrossProduct(_z) / det, r1 = _z.CrossProduct(_x) / det, r2 = _x.CrossProduct(_y) / det;
            var x = new Vector3d(r0.X, r1.X, r2.X);
            var y = new Vector3d(r0.Y, r1.Y, r2.Y);
            var z = new Vector3d(r0.Z, r1.Z, r2.Z);
            var linear = new Matrix3d(x, y, z, new Vector3d(0, 0, 0));
            return new Matrix3d(x, y, z, -(linear * _t));
        }

        public Matrix3d PreMultiplyBy(Matrix3d leftSide) => leftSide * this;
        public Matrix3d PostMultiplyBy(Matrix3d rightSide) => this * rightSide;

        public double[] ToArray()
        {
            var data = new double[16];
            for (int row = 0; row < 4; row++)
                for (int column = 0; column < 4; column++)
                    data[row * 4 + column] = this[row, column];
            return data;
        }

        public bool IsEqualTo(Matrix3d other) => IsEqualTo(other, Tolerance.Global);
        public bool IsEqualTo(Matrix3d other, Tolerance tolerance)
        {
            for (int row = 0; row < 3; row++)
                for (int column = 0; column < 4; column++)
                    if (!(Math.Abs(this[row, column] - other[row, column]) <= tolerance.EqualVector)) return false;
            return true;
        }

        public bool Equals(Matrix3d other) => IsEqualTo(other);
        public override bool Equals(object obj) => obj is Matrix3d other && IsEqualTo(other);
        public override int GetHashCode() => 0;

        public static bool operator ==(Matrix3d a, Matrix3d b) => a.IsEqualTo(b);
        public static bool operator !=(Matrix3d a, Matrix3d b) => !a.IsEqualTo(b);
        public static Matrix3d operator *(Matrix3d l, Matrix3d r) =>
            new Matrix3d(l * r._x, l * r._y, l * r._z, l * r._t + l._t);
    }

}
