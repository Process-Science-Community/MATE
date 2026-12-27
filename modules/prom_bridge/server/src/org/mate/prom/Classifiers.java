package org.mate.prom;

import org.deckfour.xes.classification.XEventAndClassifier;
import org.deckfour.xes.classification.XEventClassifier;
import org.deckfour.xes.classification.XEventLifeTransClassifier;
import org.deckfour.xes.classification.XEventNameClassifier;
import org.deckfour.xes.classification.XEventResourceClassifier;

/** The event classifiers MATE offers wherever a plugin asks for an XEventClassifier. */
public final class Classifiers {

	public enum Choice {
		EVENT_NAME, EVENT_NAME_AND_LIFECYCLE, RESOURCE
	}

	private Classifiers() {
	}

	public static XEventClassifier of(Choice choice) {
		switch (choice == null ? Choice.EVENT_NAME : choice) {
			case EVENT_NAME_AND_LIFECYCLE :
				return new XEventAndClassifier(new XEventNameClassifier(), new XEventLifeTransClassifier());
			case RESOURCE :
				return new XEventResourceClassifier();
			default :
				return new XEventNameClassifier();
		}
	}
}
