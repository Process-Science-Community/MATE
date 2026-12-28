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
			main = new Plugin(this, "MATE", Executors.newCachedThreadPool());
		}

		@Override
		protected Plugin getMainPluginContext() {
			return main;
		}

		/**
		 * A context for one run, whose plugin threads belong to {@code group}. It has a parent of its
		 * own: ProM runs a plugin on the parent's executor, and a parent keeps every child, and with
		 * it the results, for as long as it lives.
		 */
		public Plugin runContext(String label, ThreadGroup group) {
			return new Plugin(new Plugin(this, label, Executors.newCachedThreadPool(r -> {
				Thread t = new Thread(group, r, "mate-plugin");
				t.setDaemon(true);
				return t;
			})), label);
		}

		@Override
		public Class<? extends PluginContext> getPluginContextType() {
			return Plugin.class;
		}
	}

	public static final class Plugin extends AbstractPluginContext {
		private final Executor executor;

		private Plugin(GlobalContext context, String label, Executor executor) {
			super(context, label);
			this.executor = executor;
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
