package org.mate.prom;

import java.util.Set;

import org.deckfour.xes.classification.XEventClass;
import org.deckfour.xes.classification.XEventClasses;
import org.deckfour.xes.classification.XEventClassifier;
import org.deckfour.xes.info.XLogInfoFactory;
import org.deckfour.xes.model.XLog;
import org.processmining.acceptingpetrinet.models.AcceptingPetriNet;
import org.processmining.framework.plugin.PluginContext;
import org.processmining.framework.plugin.annotations.Plugin;
import org.processmining.framework.plugin.annotations.PluginVariant;
import org.processmining.models.graphbased.directed.petrinet.Petrinet;
import org.processmining.models.graphbased.directed.petrinet.elements.Transition;
import org.processmining.models.semantics.petrinet.Marking;
import org.processmining.plugins.InductiveMiner.efficienttree.EfficientTree;
import org.processmining.plugins.astar.petrinet.PetrinetReplayerWithoutILP;
import org.processmining.plugins.connectionfactories.logpetrinet.TransEvClassMapping;
import org.processmining.plugins.inductiveminer2.mining.MiningParametersAbstract;
import org.processmining.plugins.inductiveminer2.plugins.InductiveMinerPlugin;
import org.processmining.plugins.inductiveminer2.variants.MiningParametersIM;
import org.processmining.plugins.inductiveminer2.variants.MiningParametersIMInfrequent;
import org.processmining.plugins.inductiveminer2.variants.MiningParametersIMInfrequentLifeCycle;
import org.processmining.plugins.inductiveminer2.variants.MiningParametersIMLifeCycle;
import org.processmining.plugins.petrinet.replayer.PNLogReplayer;
import org.processmining.plugins.petrinet.replayer.algorithms.costbasedcomplete.CostBasedCompleteParam;
import org.processmining.plugins.petrinet.replayresult.PNRepResult;

/**
 * Headless entry points for ProM plugins that only ship a Swing-dialog
 * variant. Each adapter calls the plugin's own library code with a settings
 * bean MATE renders as a form, so the algorithm is ProM's, unchanged.
 *
 * Boot finds these like any other plugin (this class is on the class path).
 */
public class Adapters {

	public static final String CATEGORY = "MATE adapter";

	// ------------------------------------------------------------------ Inductive Miner

	public enum InductiveMinerVariant {
		IM, IMf, IMlc, IMflc
	}

	public static class InductiveMinerSettings {
		private InductiveMinerVariant variant = InductiveMinerVariant.IMf;
		private float noiseThreshold = 0.2f;
		private Classifiers.Choice classifier = Classifiers.Choice.EVENT_NAME;

		public InductiveMinerVariant getVariant() {
			return variant;
		}

		public void setVariant(InductiveMinerVariant variant) {
			this.variant = variant;
		}

		public float getNoiseThreshold() {
			return noiseThreshold;
		}

		public void setNoiseThreshold(float noiseThreshold) {
			this.noiseThreshold = Math.max(0f, Math.min(1f, noiseThreshold));
		}

		public Classifiers.Choice getClassifier() {
			return classifier;
		}

		public void setClassifier(Classifiers.Choice classifier) {
			this.classifier = classifier;
		}
	}

	@Plugin(name = "Inductive Miner", categories = {}, keywords = { "discovery", "process tree", "Petri net",
			CATEGORY }, parameterLabels = { "Event log", "Settings" }, returnLabels = { "Accepting Petri net",
					"Process tree" }, returnTypes = { AcceptingPetriNet.class,
							EfficientTree.class }, userAccessible = true, help = "Discovers a sound, block-structured process model "
									+ "(Leemans et al.). IMf filters infrequent behaviour by the noise threshold; the lifecycle "
									+ "variants use start/complete events. Runs ProM's InductiveMiner package headlessly.")
	@PluginVariant(variantLabel = "Inductive Miner", requiredParameterLabels = { 0, 1 })
	public Object[] inductiveMiner(final PluginContext context, XLog log, InductiveMinerSettings settings)
			throws Exception {
		MiningParametersAbstract parameters;
		switch (settings.getVariant()) {
			case IM :
				parameters = new MiningParametersIM();
				break;
			case IMlc :
				parameters = new MiningParametersIMLifeCycle();
				break;
			case IMflc :
				parameters = new MiningParametersIMInfrequentLifeCycle();
				break;
			default :
				parameters = new MiningParametersIMInfrequent();
		}
		if (settings.getVariant() == InductiveMinerVariant.IMf || settings.getVariant() == InductiveMinerVariant.IMflc) {
			parameters.setNoiseThreshold(settings.getNoiseThreshold());
		}
		parameters.setClassifier(Classifiers.of(settings.getClassifier()));
		org.processmining.framework.packages.PackageManager.Canceller canceller = () -> context.getProgress()
				.isCancelled();
		EfficientTree tree = InductiveMinerPlugin.mineTree(parameters.getIMLog(log), parameters, canceller);
		if (tree == null) {
			throw new IllegalStateException("Inductive Miner was cancelled.");
		}
		// postProcessTree2PetriNet reduces the tree in place; keep a copy to show.
		EfficientTree shown = tree.clone();
		AcceptingPetriNet net = InductiveMinerPlugin.postProcessTree2PetriNet(tree, canceller);
		return new Object[] { net, shown };
	}

	// ------------------------------------------------------------------ Alignments

	public static class AlignmentSettings {
		private Classifiers.Choice classifier = Classifiers.Choice.EVENT_NAME;
		private int maxStatesInThousands = 200;

		public Classifiers.Choice getClassifier() {
			return classifier;
		}

		public void setClassifier(Classifiers.Choice classifier) {
			this.classifier = classifier;
		}

		public int getMaxStatesInThousands() {
			return maxStatesInThousands;
		}

		public void setMaxStatesInThousands(int maxStatesInThousands) {
			this.maxStatesInThousands = Math.max(1, maxStatesInThousands);
		}
	}

	@Plugin(name = "Conformance checking with alignments", categories = {}, keywords = { "conformance", "fitness",
			"replay", "alignment", CATEGORY }, parameterLabels = { "Event log", "Accepting Petri net",
					"Settings" }, returnLabels = { "Alignments" }, returnTypes = {
							PNRepResult.class }, userAccessible = true, help = "Aligns every trace with the Petri net "
									+ "(cost-based, A* without ILP, from ProM's PNetReplayer package) and reports fitness. "
									+ "Transitions are matched to activities by label; invisible transitions are free, "
									+ "every log or model move of a visible transition costs 1.")
	@PluginVariant(variantLabel = "Alignments", requiredParameterLabels = { 0, 1, 2 })
	public PNRepResult alignments(final PluginContext context, XLog log, AcceptingPetriNet apn,
			AlignmentSettings settings) throws Exception {
		XEventClassifier classifier = Classifiers.of(settings.getClassifier());
		XEventClasses classes = XLogInfoFactory.createLogInfo(log, classifier).getEventClasses();
		XEventClass dummy = new XEventClass("MATE-DUMMY", classes.size());
		Petrinet net = apn.getNet();
		TransEvClassMapping mapping = new TransEvClassMapping(classifier, dummy);
		for (Transition t : net.getTransitions()) {
			XEventClass match = t.isInvisible() ? null : matchClass(classes, t.getLabel());
			mapping.put(t, match == null ? dummy : match);
		}
		CostBasedCompleteParam params = new CostBasedCompleteParam(classes.getClasses(), dummy, net.getTransitions());
		params.setInitialMarking(apn.getInitialMarking());
		Set<Marking> finals = apn.getFinalMarkings();
		params.setFinalMarkings(finals.toArray(new Marking[0]));
		params.setGUIMode(false);
		params.setCreateConn(false);
		params.setMaxNumOfStates(settings.getMaxStatesInThousands() * 1000);
		params.setCanceller(() -> context.getProgress().isCancelled());
		return new PNLogReplayer().replayLog(context, net, log, mapping, new PetrinetReplayerWithoutILP(), params);
	}

	private static XEventClass matchClass(XEventClasses classes, String label) {
		if (label == null) {
			return null;
		}
		XEventClass c = classes.getByIdentity(label);
		if (c == null) {
			c = classes.getByIdentity(label + "+complete");
		}
		if (c == null && label.endsWith("+complete")) {
			c = classes.getByIdentity(label.substring(0, label.length() - "+complete".length()));
		}
		return c;
	}
}
