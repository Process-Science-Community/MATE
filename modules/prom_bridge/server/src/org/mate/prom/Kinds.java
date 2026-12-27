package org.mate.prom;

import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

import org.deckfour.xes.model.XLog;
import org.deckfour.xes.model.impl.XLogImpl;
import org.processmining.acceptingpetrinet.models.AcceptingPetriNet;
import org.processmining.acceptingpetrinet.models.impl.AcceptingPetriNetFactory;
import org.processmining.acceptingpetrinet.models.impl.AcceptingPetriNetImpl;
import org.processmining.models.graphbased.directed.petrinet.Petrinet;
import org.processmining.models.graphbased.directed.petrinet.impl.PetrinetImpl;
import org.processmining.models.semantics.petrinet.Marking;

/**
 * The object kinds that cross the wire between MATE and ProM: an event log
 * (XES) and a Petri net with markings (PNML). Every other ProM object stays
 * inside one run and is only shown, never handed back to MATE.
 */
public final class Kinds {

	public static final String LOG = "log";
	public static final String PETRINET = "petrinet";
	public static final String ACCEPTING_PETRINET = "accepting_petrinet";
	public static final String OTHER = "other";

	/** A representative class per kind: a parameter accepts a kind if it is assignable from it. */
	private static final Map<String, Class<?>> IMPL = new LinkedHashMap<>();
	static {
		IMPL.put(LOG, XLogImpl.class);
		IMPL.put(ACCEPTING_PETRINET, AcceptingPetriNetImpl.class);
		IMPL.put(PETRINET, PetrinetImpl.class);
	}

	private Kinds() {
	}

	public static String of(Object o) {
		if (o instanceof XLog) {
			return LOG;
		}
		if (o instanceof AcceptingPetriNet) {
			return ACCEPTING_PETRINET;
		}
		if (o instanceof Petrinet) {
			return PETRINET;
		}
		return OTHER;
	}

	/** Kinds a parameter of {@code type} can be given (directly or by conversion). */
	public static List<String> acceptedBy(Class<?> type) {
		List<String> out = new ArrayList<>();
		if (type.getName().startsWith("java.")) {
			return out; // Object, List, Collection: too generic to be an exchange object
		}
		if (type == Marking.class) {
			// Results carry nets with their markings; a Marking parameter takes the initial one.
			out.add(ACCEPTING_PETRINET);
			return out;
		}
		for (Map.Entry<String, Class<?>> e : IMPL.entrySet()) {
			if (type.isAssignableFrom(e.getValue())) {
				out.add(e.getKey());
			}
		}
		// A Petri net and an accepting Petri net convert into each other.
		if (out.contains(PETRINET) && !out.contains(ACCEPTING_PETRINET)) {
			out.add(ACCEPTING_PETRINET);
		} else if (out.contains(ACCEPTING_PETRINET) && !out.contains(PETRINET)) {
			out.add(PETRINET);
		}
		return out;
	}

	public static boolean isExchangeType(Class<?> type) {
		return !acceptedBy(type).isEmpty();
	}

	/** Hand {@code value} to a parameter of {@code type}, converting between net kinds. */
	public static Object coerce(Object value, Class<?> type) {
		if (type.isInstance(value)) {
			return value;
		}
		if (value instanceof AcceptingPetriNet && type == Marking.class) {
			return ((AcceptingPetriNet) value).getInitialMarking();
		}
		if (value instanceof AcceptingPetriNet && type.isAssignableFrom(PetrinetImpl.class)) {
			return ((AcceptingPetriNet) value).getNet();
		}
		if (value instanceof Petrinet && type.isAssignableFrom(AcceptingPetriNetImpl.class)) {
			return AcceptingPetriNetFactory.createAcceptingPetriNet((Petrinet) value);
		}
		throw new IllegalArgumentException(
				"A " + Kinds.of(value) + " cannot be used where " + type.getSimpleName() + " is expected.");
	}
}
