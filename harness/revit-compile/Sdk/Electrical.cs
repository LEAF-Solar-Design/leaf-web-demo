using System;
using System.Collections.Generic;

namespace Leaf.Revit;

/// <summary>
/// Host-free three-phase electrical calculations for Studio check tools: unit conversions,
/// transformer secondary fault current, distribution load roll-up and single-failure (N-1) redundancy.
/// Pure math: no Revit calls and no I/O. Every entry point validates its inputs and throws
/// <see cref="ArgumentException"/> (fail closed) on anything non-finite, negative or out of range.
/// </summary>
public static class Electrical
{
    private const int MaxNodes = 100_000;
    private static readonly double Sqrt3 = Math.Sqrt(3.0);

    /// <summary>One node of a distribution tree (source, transformer, switchboard, PDU, rack, ...).</summary>
    /// <param name="Id">Unique, non-blank node id (ordinal comparison).</param>
    /// <param name="FedFrom">Ids of the upstream nodes feeding this node. Empty for a source. A node with N feeds
    /// sends 1/N of its total kW up each feed. Feeds must be distinct, known and must not form a cycle.</param>
    /// <param name="LoadKw">The node's own connected load in kW (finite, non-negative).</param>
    /// <param name="RatingAmps">Optional current rating in A (positive). Used for <see cref="NodeLoad.PctOfRating"/>
    /// when <paramref name="RatingKva"/> is not set.</param>
    /// <param name="RatingKva">Optional apparent-power rating in kVA (positive). Takes precedence over
    /// <paramref name="RatingAmps"/>.</param>
    /// <param name="Volts">Line-to-line voltage in V (positive). Default 415.</param>
    /// <param name="PowerFactor">Power factor in (0, 1]. Default 0.95.</param>
    public sealed record Node(string Id, IReadOnlyList<string> FedFrom, double LoadKw, double? RatingAmps = null, double? RatingKva = null, double Volts = 415, double PowerFactor = 0.95);

    /// <summary>The rolled-up load at one node.</summary>
    /// <param name="Id">The node id.</param>
    /// <param name="Kw">Own load plus everything flowing into the node from downstream, in kW.</param>
    /// <param name="Amps">Three-phase line current for <paramref name="Kw"/> at the node's volts and power factor.</param>
    /// <param name="PctOfRating">Percent of rating: <c>100*(Kw/PowerFactor)/RatingKva</c> when a kVA rating is set,
    /// else <c>100*Amps/RatingAmps</c> when an amp rating is set, else null (unrated).</param>
    public sealed record NodeLoad(string Id, double Kw, double Amps, double? PctOfRating);

    /// <summary>The outcome of losing one source node.</summary>
    /// <param name="FailedId">The node that was failed.</param>
    /// <param name="WorstId">The remaining node with the highest percent of rating (first in input order on ties);
    /// the first load left with no surviving feed when supply is lost; empty when no remaining node is rated.</param>
    /// <param name="WorstPct">The worst percent of rating; +infinity when a load lost supply; 0 when no remaining node is rated.</param>
    /// <param name="Pass">True when no load lost supply and every remaining rated node is at or under 100%.</param>
    public sealed record RedundancyCase(string FailedId, string WorstId, double WorstPct, bool Pass);

    /// <summary>Three-phase current for an apparent power: <c>kva*1000 / (sqrt(3)*V)</c>.</summary>
    /// <param name="kva">Apparent power in kVA (finite, non-negative).</param>
    /// <param name="volts">Line-to-line voltage in V (positive).</param>
    /// <returns>Line current in A.</returns>
    /// <exception cref="ArgumentException">An input is out of range or the result is not finite.</exception>
    public static double KvaToAmps3Ph(double kva, double volts)
    {
        RequireNonNegative(kva, nameof(kva));
        RequirePositive(volts, nameof(volts));
        return RequireFiniteResult(kva * 1000.0 / (Sqrt3 * volts), nameof(kva));
    }

    /// <summary>Three-phase current for a real power: <c>kw*1000 / (sqrt(3)*V*pf)</c>.</summary>
    /// <param name="kw">Real power in kW (finite, non-negative).</param>
    /// <param name="volts">Line-to-line voltage in V (positive).</param>
    /// <param name="pf">Power factor in (0, 1]. Default 1.</param>
    /// <returns>Line current in A.</returns>
    /// <exception cref="ArgumentException">An input is out of range or the result is not finite.</exception>
    public static double KwToAmps3Ph(double kw, double volts, double pf = 1.0)
    {
        RequireNonNegative(kw, nameof(kw));
        RequirePositive(volts, nameof(volts));
        RequirePowerFactor(pf, nameof(pf));
        return RequireFiniteResult(kw * 1000.0 / (Sqrt3 * volts * pf), nameof(kw));
    }

    /// <summary>
    /// Symmetrical three-phase fault current at a transformer secondary: secondary full-load amps divided by the
    /// per-unit impedance. With a finite utility short-circuit level the utility impedance on the transformer base,
    /// <c>kva / (MVA*1000)</c>, is added to <c>impedancePct/100</c>; infinity means an infinite bus.
    /// </summary>
    /// <param name="kva">Transformer rating in kVA (positive).</param>
    /// <param name="secondaryVolts">Secondary line-to-line voltage in V (positive).</param>
    /// <param name="impedancePct">Transformer percent impedance (positive), e.g. 5.75.</param>
    /// <param name="utilityShortCircuitMva">Utility short-circuit level in MVA (positive or +infinity). Default infinite bus.</param>
    /// <returns>Fault current in kA.</returns>
    /// <exception cref="ArgumentException">An input is out of range or the result is not finite.</exception>
    public static double FaultCurrentKa(double kva, double secondaryVolts, double impedancePct, double utilityShortCircuitMva = double.PositiveInfinity)
    {
        RequirePositive(kva, nameof(kva));
        RequirePositive(secondaryVolts, nameof(secondaryVolts));
        RequirePositive(impedancePct, nameof(impedancePct));
        if (double.IsNaN(utilityShortCircuitMva) || utilityShortCircuitMva <= 0)
            throw new ArgumentException("Utility short-circuit MVA must be positive (or +infinity for an infinite bus).", nameof(utilityShortCircuitMva));
        double zPu = impedancePct / 100.0;
        if (!double.IsPositiveInfinity(utilityShortCircuitMva)) zPu += kva / (utilityShortCircuitMva * 1000.0);
        return RequireFiniteResult(KvaToAmps3Ph(kva, secondaryVolts) / zPu / 1000.0, nameof(impedancePct));
    }

    /// <summary>
    /// Rolls load up a distribution graph. Each node's own kW flows upward; a node with N feeds sends 1/N of its
    /// total kW up each feed. Runs in topological order, O(nodes + edges).
    /// </summary>
    /// <param name="nodes">The nodes (at most 100,000).</param>
    /// <returns>One <see cref="NodeLoad"/> per input node, in input order.</returns>
    /// <exception cref="ArgumentException">Invalid node values, a duplicate id, an unknown or repeated feed id,
    /// a cycle, or more than 100,000 nodes.</exception>
    public static IReadOnlyList<NodeLoad> RollUp(IEnumerable<Node> nodes)
    {
        var g = BuildGraph(nodes);
        var kw = Flow(g, null);
        var result = new NodeLoad[g.Nodes.Length];
        for (int i = 0; i < result.Length; i++) result[i] = ToNodeLoad(g.Nodes[i], kw[i]);
        return Array.AsReadOnly(result);
    }

    /// <summary>
    /// Single-failure (N-1) check. For each source id, in order: the node is removed together with everything fed
    /// only through it; each load that had a path through it sends its full share to its surviving feeds, split
    /// equally; the graph is rolled up again ignoring the failed node. A load (own kW above zero) left with no
    /// surviving feed fails the case with <c>WorstPct</c> = +infinity.
    /// </summary>
    /// <param name="nodes">The nodes (at most 100,000).</param>
    /// <param name="sourceIds">Ids of the nodes to fail one at a time; each must be a known node id.</param>
    /// <returns>One <see cref="RedundancyCase"/> per source id, in order.</returns>
    /// <exception cref="ArgumentException">Any <see cref="RollUp"/> validation failure, or an unknown source id.</exception>
    public static IReadOnlyList<RedundancyCase> CheckSingleFailure(IEnumerable<Node> nodes, IEnumerable<string> sourceIds)
    {
        var g = BuildGraph(nodes);
        if (sourceIds == null) throw new ArgumentNullException(nameof(sourceIds));
        var failedList = new List<int>();
        foreach (var id in sourceIds)
        {
            if (failedList.Count >= MaxNodes) throw new ArgumentException($"At most {MaxNodes} source ids are allowed.", nameof(sourceIds));
            if (id == null || !g.Index.TryGetValue(id, out int f))
                throw new ArgumentException($"Unknown source id '{id}'.", nameof(sourceIds));
            failedList.Add(f);
        }

        int n = g.Nodes.Length;
        var alive = new bool[n];
        var cases = new RedundancyCase[failedList.Count];
        for (int c = 0; c < cases.Length; c++)
        {
            int failed = failedList[c];
            string failedId = g.Nodes[failed].Id;

            // Parents before children: a node survives when it is not the failed node and is either a source
            // (no feeds) or has at least one surviving feed.
            for (int k = n - 1; k >= 0; k--)
            {
                int i = g.Order[k];
                if (i == failed) { alive[i] = false; continue; }
                var feeds = g.Feeds[i];
                bool any = feeds.Length == 0;
                for (int j = 0; j < feeds.Length && !any; j++) any = alive[feeds[j]];
                alive[i] = any;
            }

            int lost = -1;
            for (int i = 0; i < n; i++)
                if (i != failed && !alive[i] && g.Nodes[i].LoadKw > 0) { lost = i; break; }
            if (lost >= 0)
            {
                cases[c] = new RedundancyCase(failedId, g.Nodes[lost].Id, double.PositiveInfinity, false);
                continue;
            }

            var kw = Flow(g, alive);
            string worstId = string.Empty;
            double worstPct = 0;
            bool found = false, pass = true;
            for (int i = 0; i < n; i++)
            {
                if (!alive[i]) continue;
                var load = ToNodeLoad(g.Nodes[i], kw[i]);
                if (load.PctOfRating is not double pct) continue;
                if (pct > 100.0) pass = false;
                if (!found || pct > worstPct) { worstId = load.Id; worstPct = pct; found = true; }
            }
            cases[c] = new RedundancyCase(failedId, worstId, worstPct, pass);
        }
        return Array.AsReadOnly(cases);
    }

    private sealed class Graph
    {
        public Graph(Node[] nodes, int[][] feeds, int[] order, Dictionary<string, int> index)
        {
            Nodes = nodes;
            Feeds = feeds;
            Order = order;
            Index = index;
        }

        public Node[] Nodes { get; }
        public int[][] Feeds { get; }
        /// <summary>Topological order: every node appears after all nodes it feeds (children before parents).</summary>
        public int[] Order { get; }
        public Dictionary<string, int> Index { get; }
    }

    private static Graph BuildGraph(IEnumerable<Node> nodes)
    {
        if (nodes == null) throw new ArgumentNullException(nameof(nodes));
        var list = new List<Node>();
        foreach (var node in nodes)
        {
            if (list.Count >= MaxNodes) throw new ArgumentException($"At most {MaxNodes} nodes are allowed.", nameof(nodes));
            ValidateNode(node, list.Count);
            list.Add(node);
        }

        int n = list.Count;
        var arr = list.ToArray();
        var index = new Dictionary<string, int>(n, StringComparer.Ordinal);
        for (int i = 0; i < n; i++)
        {
            if (index.ContainsKey(arr[i].Id)) throw new ArgumentException($"Duplicate node id '{arr[i].Id}'.", nameof(nodes));
            index.Add(arr[i].Id, i);
        }

        var feeds = new int[n][];
        var pendingChildren = new int[n];
        var seen = new int[n];
        for (int i = 0; i < n; i++) seen[i] = -1;
        for (int i = 0; i < n; i++)
        {
            var fedFrom = arr[i].FedFrom;
            int count = fedFrom.Count;
            if (count < 0 || count > n)
                throw new ArgumentException($"Node '{arr[i].Id}' lists more feeds than there are nodes.", nameof(nodes));
            var ids = new int[count];
            for (int j = 0; j < count; j++)
            {
                string? feedId = fedFrom[j];
                if (feedId == null || !index.TryGetValue(feedId, out int p))
                    throw new ArgumentException($"Node '{arr[i].Id}' is fed from unknown node '{feedId}'.", nameof(nodes));
                if (p == i) throw new ArgumentException($"Node '{arr[i].Id}' feeds itself (cycle).", nameof(nodes));
                if (seen[p] == i) throw new ArgumentException($"Node '{arr[i].Id}' lists feed '{feedId}' more than once.", nameof(nodes));
                seen[p] = i;
                ids[j] = p;
                pendingChildren[p]++;
            }
            feeds[i] = ids;
        }

        // Kahn's algorithm from the leaves upward: each node and each edge is visited once.
        var order = new int[n];
        int head = 0, tail = 0;
        for (int i = 0; i < n; i++) if (pendingChildren[i] == 0) order[tail++] = i;
        while (head < tail)
        {
            int i = order[head++];
            var ids = feeds[i];
            for (int j = 0; j < ids.Length; j++)
                if (--pendingChildren[ids[j]] == 0) order[tail++] = ids[j];
        }
        if (tail != n)
        {
            for (int i = 0; i < n; i++)
                if (pendingChildren[i] > 0)
                    throw new ArgumentException($"The feed graph contains a cycle (unresolved at node '{arr[i].Id}').", nameof(nodes));
        }
        return new Graph(arr, feeds, order, index);
    }

    /// <summary>Rolls kW up in topological order. When <paramref name="alive"/> is set, dead nodes are skipped
    /// and each live node splits its total equally across its live feeds only.</summary>
    private static double[] Flow(Graph g, bool[]? alive)
    {
        var kw = new double[g.Nodes.Length];
        foreach (int i in g.Order)
        {
            if (alive != null && !alive[i]) continue;
            double total = kw[i] + g.Nodes[i].LoadKw;
            if (!IsFinite(total)) throw new ArgumentException($"The rolled-up load at node '{g.Nodes[i].Id}' is not finite.", "nodes");
            kw[i] = total;
            var feeds = g.Feeds[i];
            int live = 0;
            for (int j = 0; j < feeds.Length; j++) if (alive == null || alive[feeds[j]]) live++;
            if (live == 0) continue;
            double share = total / live;
            for (int j = 0; j < feeds.Length; j++) if (alive == null || alive[feeds[j]]) kw[feeds[j]] += share;
        }
        return kw;
    }

    private static NodeLoad ToNodeLoad(Node node, double kw)
    {
        double amps = KwToAmps3Ph(kw, node.Volts, node.PowerFactor);
        double? pct = node.RatingKva is double kva ? 100.0 * (kw / node.PowerFactor) / kva
            : node.RatingAmps is double ra ? 100.0 * amps / ra
            : (double?)null;
        return new NodeLoad(node.Id, kw, amps, pct);
    }

    private static void ValidateNode(Node? node, int position)
    {
        if (node == null) throw new ArgumentException($"Node at position {position} is null.", "nodes");
        if (string.IsNullOrWhiteSpace(node.Id)) throw new ArgumentException($"Node at position {position} has a blank id.", "nodes");
        if (node.FedFrom == null) throw new ArgumentException($"Node '{node.Id}' has a null FedFrom list.", "nodes");
        if (!IsFinite(node.LoadKw) || node.LoadKw < 0)
            throw new ArgumentException($"Node '{node.Id}' LoadKw must be finite and non-negative.", "nodes");
        if (node.RatingAmps is double ra && !(IsFinite(ra) && ra > 0))
            throw new ArgumentException($"Node '{node.Id}' RatingAmps must be finite and positive.", "nodes");
        if (node.RatingKva is double rk && !(IsFinite(rk) && rk > 0))
            throw new ArgumentException($"Node '{node.Id}' RatingKva must be finite and positive.", "nodes");
        if (!IsFinite(node.Volts) || node.Volts <= 0)
            throw new ArgumentException($"Node '{node.Id}' Volts must be finite and positive.", "nodes");
        if (!IsFinite(node.PowerFactor) || node.PowerFactor <= 0 || node.PowerFactor > 1)
            throw new ArgumentException($"Node '{node.Id}' PowerFactor must be in (0, 1].", "nodes");
    }

    private static bool IsFinite(double v) => !double.IsNaN(v) && !double.IsInfinity(v);

    private static void RequireNonNegative(double v, string name)
    {
        if (!IsFinite(v) || v < 0) throw new ArgumentException($"{name} must be finite and non-negative.", name);
    }

    private static void RequirePositive(double v, string name)
    {
        if (!IsFinite(v) || v <= 0) throw new ArgumentException($"{name} must be finite and positive.", name);
    }

    private static void RequirePowerFactor(double v, string name)
    {
        if (!IsFinite(v) || v <= 0 || v > 1) throw new ArgumentException($"{name} must be in (0, 1].", name);
    }

    private static double RequireFiniteResult(double v, string name)
    {
        if (!IsFinite(v)) throw new ArgumentException($"{name} is too large: the result is not finite.", name);
        return v;
    }
}
