// Stand-in for Autodesk.AutoCAD.Geometry.Tolerance, used only by ported Branch code.
// This folder is compiled into an isolated port assembly that needs it and into
// nothing else (see tools/branch_port/README.md). It holds value types only: drawing
// database, editor, application and colour types are never stood in for.
namespace Autodesk.AutoCAD.Geometry
{
    /// <summary>Equality tolerance for points (a distance) and vectors (a length).</summary>
    public struct Tolerance
    {
        private static Tolerance _global = new Tolerance(1e-10, 1e-10);
        private static readonly object _gate = new object();

        public Tolerance(double equalVector, double equalPoint)
        {
            // Fails closed: a NaN or negative tolerance would make every comparison false.
            if (!(equalVector >= 0.0) || double.IsInfinity(equalVector))
                throw new System.ArgumentOutOfRangeException(nameof(equalVector));
            if (!(equalPoint >= 0.0) || double.IsInfinity(equalPoint))
                throw new System.ArgumentOutOfRangeException(nameof(equalPoint));
            EqualVector = equalVector;
            EqualPoint = equalPoint;
        }

        public double EqualVector { get; }
        public double EqualPoint { get; }

        /// <summary>The tolerance used by ==, Equals and IsEqualTo without a tolerance.</summary>
        public static Tolerance Global
        {
            get { lock (_gate) return _global; }
            set { lock (_gate) _global = value; }
        }
    }
}
