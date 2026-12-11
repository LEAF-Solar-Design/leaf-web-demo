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

    public partial struct Matrix3d
    {
        public static Matrix3d Mirroring(Point3d p) => Scaling(-1.0, p);
        internal double ScaleXY => Math.Sqrt(Math.Abs(this[0, 0] * this[1, 1] - this[0, 1] * this[1, 0]));
        internal double RotationZ => Math.Atan2(this[1, 0], this[0, 0]);
    }
}
