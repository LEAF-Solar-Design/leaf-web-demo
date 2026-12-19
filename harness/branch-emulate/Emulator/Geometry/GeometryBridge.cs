// Small emulator-only additions on top of vendored utility-estimation cshost/Ports/Geometry.
using System;

namespace Autodesk.AutoCAD.Geometry
{
    public partial struct Vector3d
    {
        public Vector3d GetPerpendicularVector() =>
            Math.Abs(X) < 0.9 ? CrossProduct(XAxis).GetNormal() : CrossProduct(YAxis).GetNormal();
    }

    public struct Scale3d
    {
        public Scale3d(double factor) : this(factor, factor, factor) { }
        public Scale3d(double x, double y, double z) { X = x; Y = y; Z = z; }
        public double X { get; }
        public double Y { get; }
        public double Z { get; }
    }

    public sealed class Plane
    {
        public Plane(Point3d origin, Vector3d normal)
        {
            PointOnPlane = origin;
            Normal = normal.GetNormal();
        }
        public Point3d PointOnPlane { get; }
        public Vector3d Normal { get; }
    }

    public partial struct Matrix3d
    {
        public static Matrix3d Mirroring(Point3d p) => Scaling(-1.0, p);
        public static Matrix3d Mirroring(Plane plane)
        {
            if (plane == null) throw new ArgumentNullException(nameof(plane));
            var n = plane.Normal;
            double d = plane.PointOnPlane.GetAsVector().DotProduct(n);
            return new Matrix3d(new[]
            {
                1.0 - 2.0 * n.X * n.X, -2.0 * n.X * n.Y, -2.0 * n.X * n.Z, 2.0 * d * n.X,
                -2.0 * n.Y * n.X, 1.0 - 2.0 * n.Y * n.Y, -2.0 * n.Y * n.Z, 2.0 * d * n.Y,
                -2.0 * n.Z * n.X, -2.0 * n.Z * n.Y, 1.0 - 2.0 * n.Z * n.Z, 2.0 * d * n.Z,
                0.0, 0.0, 0.0, 1.0,
            });
        }
        internal double ScaleXY => Math.Sqrt(Math.Abs(this[0, 0] * this[1, 1] - this[0, 1] * this[1, 0]));
        internal double RotationZ => Math.Atan2(this[1, 0], this[0, 0]);
    }
}
