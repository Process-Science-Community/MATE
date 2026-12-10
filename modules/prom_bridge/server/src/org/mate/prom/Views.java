package org.mate.prom;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.InputStream;
import java.lang.reflect.Array;
import java.nio.file.Files;
import java.util.ArrayList;
import java.util.Collection;
import java.util.HashMap;
import java.util.IdentityHashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.TreeSet;

import org.deckfour.xes.classification.XEventNameClassifier;
import org.deckfour.xes.extension.std.XConceptExtension;
import org.deckfour.xes.in.XUniversalParser;
import org.deckfour.xes.model.XEvent;
import org.deckfour.xes.model.XLog;
import org.processmining.models.graphbased.directed.petrinet.analysis.NetAnalysisInformation;
import org.deckfour.xes.model.XTrace;
import org.deckfour.xes.out.XesXmlSerializer;
import org.processmining.acceptingpetrinet.models.AcceptingPetriNet;
import org.processmining.acceptingpetrinet.models.impl.AcceptingPetriNetFactory;
import org.processmining.framework.plugin.PluginContext;
import org.processmining.models.graphbased.directed.DirectedGraph;
import org.processmining.models.graphbased.directed.DirectedGraphEdge;
import org.processmining.models.graphbased.directed.DirectedGraphNode;
import org.processmining.models.graphbased.directed.petrinet.Petrinet;
import org.processmining.models.graphbased.directed.petrinet.PetrinetEdge;
import org.processmining.models.graphbased.directed.petrinet.elements.Place;
import org.processmining.models.graphbased.directed.petrinet.elements.Transition;
import org.processmining.models.semantics.petrinet.Marking;
import org.processmining.plugins.graphviz.dot.Dot;
import org.processmining.plugins.petrinet.replayresult.PNRepResult;
import org.processmining.plugins.replayer.replayresult.SyncReplayResult;

import com.google.gson.JsonArray;
import com.google.gson.JsonObject;

/**
 * Exchange (XES / PNML in and out) and the views MATE draws a ProM object
 * with. The view JSON uses the shapes of MATE's Ocelescope Bridge views:
 * graph, table, dot, json (text) and error.
 */
public final class Views {

	static final int MAX_GRAPH_NODES = 3000;
	static final int MAX_TEXT = 200_000;
	static final int MAX_ROWS = 5000;

	private Views() {
	}

	// ------------------------------------------------------------------ exchange

	static Object importObject(PluginContext context, String kind, String fileName, InputStream body) throws Exception {
		if (Kinds.LOG.equals(kind)) {
			String suffix = fileName != null && fileName.endsWith(".gz") ? ".xes.gz" : ".xes";
			File tmp = File.createTempFile("mate-log-", suffix);
			try {
				Files.copy(body, tmp.toPath(), java.nio.file.StandardCopyOption.REPLACE_EXISTING);
				Collection<XLog> logs = new XUniversalParser().parse(tmp);
				if (logs == null || logs.isEmpty()) {
					throw new IllegalArgumentException("The file contains no event log.");
				}
				XLog log = logs.iterator().next();
				// Several plugins take the log's first declared classifier and fail without one.
				if (log.getClassifiers().isEmpty()) {
					log.getClassifiers().add(new XEventNameClassifier());
				}
				return log;
			} finally {
				tmp.delete();
			}
		}
		if (Kinds.ACCEPTING_PETRINET.equals(kind) || Kinds.PETRINET.equals(kind)) {
			return AcceptingPetriNetFactory.importFromStream(context, body);
		}
		throw new IllegalArgumentException("Cannot import objects of kind " + kind);
	}

	/** File name suffix of the exchange format of {@code o}, or null if it has none. */
	static String exportSuffix(Object o) {
		String kind = Kinds.of(o);
		if (Kinds.LOG.equals(kind)) {
			return ".xes";
		}
		if (Kinds.PETRINET.equals(kind) || Kinds.ACCEPTING_PETRINET.equals(kind)) {
			return ".pnml";
		}
		return null;
	}

	static byte[] export(PluginContext context, Object o) throws Exception {
		if (o instanceof XLog) {
			ByteArrayOutputStream out = new ByteArrayOutputStream();
			new XesXmlSerializer().serialize((XLog) o, out);
			return out.toByteArray();
		}
		AcceptingPetriNet apn = o instanceof AcceptingPetriNet ? (AcceptingPetriNet) o
				: o instanceof Petrinet ? AcceptingPetriNetFactory.createAcceptingPetriNet((Petrinet) o) : null;
		if (apn != null) {
			File tmp = File.createTempFile("mate-net-", ".pnml");
			try {
				apn.exportToFile(context, tmp);
				return Files.readAllBytes(tmp.toPath());
			} finally {
				tmp.delete();
			}
		}
		throw new IllegalArgumentException("This result has no exchange format.");
	}

	// ------------------------------------------------------------------ views

	static JsonObject view(Object o) {
		try {
			if (o == null) {
				return text("(no result)");
			}
			if (o instanceof XLog) {
				return logView((XLog) o);
			}
			if (o instanceof AcceptingPetriNet) {
				AcceptingPetriNet apn = (AcceptingPetriNet) o;
				Set<Marking> finals = apn.getFinalMarkings();
				return petriNetView(apn.getNet(), apn.getInitialMarking(), finals);
			}
			if (o instanceof Petrinet) {
				return petriNetView((Petrinet) o, null, null);
			}
			if (o instanceof DirectedGraph) {
				return graphView((DirectedGraph<?, ?>) o);
			}
			if (o instanceof Dot) {
				JsonObject v = new JsonObject();
				v.addProperty("type", "dot");
				v.addProperty("dot", o.toString());
				return v;
			}
			if (o instanceof PNRepResult) {
				return replayView((PNRepResult) o);
			}
			if (o instanceof Map) {
				return mapView((Map<?, ?>) o);
			}
			return text(describe(o));
		} catch (Throwable e) {
			JsonObject v = new JsonObject();
			v.addProperty("type", "error");
			v.addProperty("message", "This result could not be shown: " + e);
			return v;
		}
	}

	static JsonObject text(String s) {
		JsonObject v = new JsonObject();
		v.addProperty("type", "json");
		boolean cut = s.length() > MAX_TEXT;
		v.addProperty("text", cut ? s.substring(0, MAX_TEXT) : s);
		v.addProperty("truncated", cut);
		return v;
	}

	private static String describe(Object o) {
		if (o.getClass().isArray()) {
			StringBuilder b = new StringBuilder();
			for (int i = 0; i < Array.getLength(o) && b.length() < MAX_TEXT; i++) {
				b.append(Array.get(o, i)).append('\n');
			}
			return b.toString();
		}
		if (o instanceof Collection) {
			StringBuilder b = new StringBuilder();
			for (Object e : (Collection<?>) o) {
				if (b.length() >= MAX_TEXT) {
					break;
				}
				b.append(e).append('\n');
			}
			return b.toString();
		}
		if (o instanceof NetAnalysisInformation) {
			NetAnalysisInformation<?> info = (NetAnalysisInformation<?>) o;
			return info.getLabel() + ": " + info.getValue();
		}
		String s = String.valueOf(o);
		// Object.toString(): no text form, so name the type instead of printing a hash.
		if (s.startsWith(o.getClass().getName() + "@")) {
			return "A ProM " + o.getClass().getSimpleName() + " object without a text form. Pass it on to another plugin.";
		}
		return s;
	}

	private static JsonObject logView(XLog log) {
		Map<String, int[]> counts = new LinkedHashMap<>();
		int events = 0;
		for (XTrace trace : log) {
			Set<String> seen = new TreeSet<>();
			for (XEvent e : trace) {
				String a = XConceptExtension.instance().extractName(e);
				a = a == null ? "(unnamed)" : a;
				int[] c = counts.computeIfAbsent(a, k -> new int[2]);
				c[0]++;
				if (seen.add(a)) {
					c[1]++;
				}
				events++;
			}
		}
		JsonArray columns = new JsonArray();
		columns.add(column("activity", "Activity", "string"));
		columns.add(column("events", "Events", "number"));
		columns.add(column("cases", "Cases", "number"));
		JsonArray rows = new JsonArray();
		List<Map.Entry<String, int[]>> sorted = new ArrayList<>(counts.entrySet());
		sorted.sort((a, b) -> b.getValue()[0] - a.getValue()[0]);
		for (Map.Entry<String, int[]> e : sorted) {
			JsonObject r = new JsonObject();
			r.addProperty("activity", e.getKey());
			r.addProperty("events", e.getValue()[0]);
			r.addProperty("cases", e.getValue()[1]);
			rows.add(r);
		}
		JsonObject v = table(columns, rows);
		v.addProperty("caption", log.size() + " cases, " + events + " events");
		return v;
	}

	private static JsonObject petriNetView(Petrinet net, Marking initial, Set<Marking> finals) {
		if (net.getNodes().size() > MAX_GRAPH_NODES) {
			return text("The Petri net has " + net.getNodes().size() + " nodes, too many to draw. Download it as PNML.");
		}
		Map<Object, String> ids = new IdentityHashMap<>();
		JsonArray nodes = new JsonArray();
		Marking fin = finals == null || finals.isEmpty() ? null : finals.iterator().next();
		for (Place p : net.getPlaces()) {
			String id = "p" + ids.size();
			ids.put(p, id);
			JsonObject n = node(id, null, "circle");
			n.addProperty("width", 28);
			n.addProperty("height", 28);
			int tokens = initial == null ? 0 : initial.occurrences(p);
			if (tokens > 0) {
				n.addProperty("tokens", tokens);
			}
			if (fin != null && fin.occurrences(p) > 0) {
				n.addProperty("double_border", true);
			}
			n.addProperty("label_pos", "bottom");
			n.addProperty("tooltip", p.getLabel());
			nodes.add(n);
		}
		for (Transition t : net.getTransitions()) {
			String id = "t" + ids.size();
			ids.put(t, id);
			JsonObject n = node(id, t.isInvisible() ? null : t.getLabel(), "rectangle");
			if (t.isInvisible()) {
				n.addProperty("color", "#1f1f1f");
				n.addProperty("width", 12);
				n.addProperty("height", 36);
			}
			nodes.add(n);
		}
		JsonArray edges = new JsonArray();
		for (PetrinetEdge<?, ?> e : net.getEdges()) {
			String s = ids.get(e.getSource());
			String t = ids.get(e.getTarget());
			if (s == null || t == null) {
				continue;
			}
			edges.add(edge("e" + edges.size(), s, t, null));
		}
		return graph(nodes, edges);
	}

	private static JsonObject graphView(DirectedGraph<?, ?> g) {
		if (g.getNodes().size() > MAX_GRAPH_NODES) {
			return text("The graph has " + g.getNodes().size() + " nodes, too many to draw.");
		}
		Map<Object, String> ids = new HashMap<>();
		JsonArray nodes = new JsonArray();
		for (DirectedGraphNode n : g.getNodes()) {
			String id = "n" + ids.size();
			ids.put(n, id);
			String cls = n.getClass().getSimpleName().toLowerCase();
			String shape = cls.contains("gateway") ? "diamond"
					: cls.contains("event") || cls.contains("place") || cls.contains("state") ? "circle" : "rectangle";
			JsonObject node = node(id, n.getLabel(), shape);
			if ("circle".equals(shape)) {
				node.addProperty("label_pos", "bottom");
			}
			nodes.add(node);
		}
		JsonArray edges = new JsonArray();
		for (DirectedGraphEdge<?, ?> e : g.getEdges()) {
			String s = ids.get(e.getSource());
			String t = ids.get(e.getTarget());
			if (s == null || t == null) {
				continue;
			}
			String label = e.getLabel();
			edges.add(edge("e" + edges.size(), s, t, label == null || label.isEmpty() ? null : label));
		}
		return graph(nodes, edges);
	}

	private static JsonObject replayView(PNRepResult result) {
		Set<String> keys = new TreeSet<>();
		for (SyncReplayResult r : result) {
			keys.addAll(r.getInfo().keySet());
		}
		JsonArray columns = new JsonArray();
		columns.add(column("cases", "Cases", "number"));
		columns.add(column("moves", "Moves", "number"));
		for (String k : keys) {
			columns.add(column(k, k, "number"));
		}
		JsonArray rows = new JsonArray();
		List<SyncReplayResult> sorted = new ArrayList<>(result);
		sorted.sort((a, b) -> b.getTraceIndex().size() - a.getTraceIndex().size());
		for (SyncReplayResult r : sorted) {
			if (rows.size() >= MAX_ROWS) {
				break;
			}
			JsonObject row = new JsonObject();
			row.addProperty("cases", r.getTraceIndex().size());
			row.addProperty("moves", r.getStepTypes().size());
			for (Map.Entry<String, Double> e : r.getInfo().entrySet()) {
				if (e.getValue() != null && Double.isFinite(e.getValue())) {
					row.addProperty(e.getKey(), e.getValue());
				}
			}
			rows.add(row);
		}
		JsonObject v = table(columns, rows);
		StringBuilder caption = new StringBuilder();
		for (Map.Entry<String, Object> e : new java.util.TreeMap<>(result.getInfo()).entrySet()) {
			caption.append(caption.length() == 0 ? "" : " · ").append(e.getKey()).append(": ").append(e.getValue());
		}
		v.addProperty("caption", caption.toString());
		return v;
	}

	private static JsonObject mapView(Map<?, ?> map) {
		JsonArray columns = new JsonArray();
		columns.add(column("key", "Key", "string"));
		columns.add(column("value", "Value", "string"));
		JsonArray rows = new JsonArray();
		for (Map.Entry<?, ?> e : map.entrySet()) {
			if (rows.size() >= MAX_ROWS) {
				break;
			}
			JsonObject r = new JsonObject();
			r.addProperty("key", String.valueOf(e.getKey()));
			r.addProperty("value", String.valueOf(e.getValue()));
			rows.add(r);
		}
		return table(columns, rows);
	}

	// ------------------------------------------------------------------ builders

	private static JsonObject graph(JsonArray nodes, JsonArray edges) {
		JsonObject v = new JsonObject();
		v.addProperty("type", "graph");
		v.add("nodes", nodes);
		v.add("edges", edges);
		return v;
	}

	private static JsonObject table(JsonArray columns, JsonArray rows) {
		JsonObject v = new JsonObject();
		v.addProperty("type", "table");
		v.add("columns", columns);
		v.add("rows", rows);
		return v;
	}

	private static JsonObject node(String id, String label, String shape) {
		JsonObject n = new JsonObject();
		n.addProperty("id", id);
		if (label != null) {
			n.addProperty("label", label);
		}
		n.addProperty("shape", shape);
		return n;
	}

	private static JsonObject edge(String id, String source, String target, String label) {
		JsonObject e = new JsonObject();
		e.addProperty("id", id);
		e.addProperty("source", source);
		e.addProperty("target", target);
		if (label != null) {
			e.addProperty("label", label);
		}
		return e;
	}

	private static JsonObject column(String id, String label, String type) {
		JsonObject c = new JsonObject();
		c.addProperty("id", id);
		c.addProperty("label", label);
		c.addProperty("data_type", type);
		return c;
	}
}
