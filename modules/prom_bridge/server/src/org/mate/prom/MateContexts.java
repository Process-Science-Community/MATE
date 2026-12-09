package org.mate.prom;

import java.util.concurrent.Executor;
import java.util.concurrent.Executors;

import org.processmining.framework.plugin.GlobalContext;
import org.processmining.framework.plugin.PluginContext;
import org.processmining.framework.plugin.Progress;
import org.processmining.framework.plugin.impl.AbstractGlobalContext;
import org.processmining.framework.plugin.impl.AbstractPluginContext;

/**
 * Headless ProM contexts, modelled on ProM's own CLI contexts
 * (org.processmining.contexts.cli). Plugin variants that need a UIPluginContext
 * (a Swing wizard) do not accept this context, so ProM's plugin manager leaves
 * them out of the catalog by itself.
 */
public final class MateContexts {

	private MateContexts() {
	}

	public static final class Global extends AbstractGlobalContext {
		private final Plugin main;

		public Global() {
			super();
			main = new Plugin(this, "MATE");
		}

		@Override
		protected Plugin getMainPluginContext() {
			return main;
		}

		public Plugin main() {
			return main;
		}

		@Override
		public Class<? extends PluginContext> getPluginContextType() {
			return Plugin.class;
		}
	}

	public static final class Plugin extends AbstractPluginContext {
		private final Executor executor;

		public Plugin(GlobalContext context, String label) {
			super(context, label);
			executor = Executors.newCachedThreadPool();
		}

		private Plugin(Plugin parent, String label) {
			super(parent, label);
			// Sub-tasks share the pool of the plugin that started them.
			executor = parent.getExecutor();
		}

		@Override
		protected synchronized PluginContext createTypedChildContext(String label) {
			return new Plugin(this, label);
		}

		@Override
		public Executor getExecutor() {
			return executor;
		}

		@Override
		public Progress getProgress() {
			return progress;
		}
	}
}
