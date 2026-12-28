package org.mate.prom;

import java.beans.BeanInfo;
import java.beans.Introspector;
import java.beans.PropertyDescriptor;
import java.lang.reflect.Constructor;
import java.lang.reflect.Method;
import java.lang.reflect.Modifier;
import java.net.URL;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;

import org.deckfour.xes.classification.XEventClassifier;
import org.processmining.contexts.uitopia.annotations.UIExportPlugin;
import org.processmining.contexts.uitopia.annotations.UIImportPlugin;

import org.processmining.framework.packages.PackageDescriptor;
import org.processmining.framework.plugin.PluginDescriptor;
import org.processmining.framework.plugin.PluginManager;

import com.google.gson.JsonArray;
import com.google.gson.JsonElement;
import com.google.gson.JsonNull;
import com.google.gson.JsonObject;
import com.google.gson.JsonPrimitive;

/**
 * Describes the headless-runnable plugin variants and turns form values into
 * the Java parameter objects a variant takes.
 *
 * A parameter is one of
 * <ul>
 * <li><b>input</b>: an event log or Petri net (the MATE log, or an earlier result),
 * <li><b>setting</b>: a primitive, String, enum, event classifier, or a parameter
 * bean with a public no-argument constructor whose simple properties become
 * form fields,
 * <li><b>object</b>: any other type some plugin returns (a process tree, a
 * heuristics net, ...), supplied from an earlier result in the same session.
 * </ul>
 * A variant with a parameter that is none of these (a File, a URL, an abstract
 * parameter class nothing returns) is left out of the catalog.
 */
public final class Catalog {

	/** Only classes named like a parameter object become a settings form (not e.g. a model with setters). */
	private static final java.util.regex.Pattern SETTINGS_NAME = java.util.regex.Pattern
			.compile("(Parameters?|Settings?|Config(uration)?|Options?|Params?)$");

	/**
	 * Variants that only work after their Swing dialog filled in defaults
	 * (they fail with a NullPointerException headlessly). Each has a sibling
	 * variant with a settings form that works.
	 */
	private static final Set<String> BROKEN_HEADLESS = new HashSet<>(java.util.Arrays.asList(
			"Mine Heuristics Net using Default Settings (1)", "Mine Heuristics Net using Default Settings (2)"));

	private Catalog() {
	}

	/** Names the Java method, not its index: ProM numbers a plugin's methods anew at every start. */
	public static String variantId(PluginDescriptor p, int method) {
		StringBuilder signature = new StringBuilder(String.valueOf(methodName(p, method)));
		for (Class<?> type : p.getParameterTypes(method)) {
			signature.append(',').append(type.getName());
		}
		return p.getID().toString() + "#" + Server.sha256(signature.toString());
	}

	public static JsonObject describe(PluginManager manager) {
		List<PluginDescriptor> all = new ArrayList<>();
		Set<Class<?>> produced = new HashSet<>();
		for (PluginDescriptor p : manager.getAllPlugins(true)) {
			all.add(p);
			if (!hidden(p)) {
				produced.addAll(p.getReturnTypes());
			}
		}
		JsonArray plugins = new JsonArray();
		int runnable = 0;
		int skipped = 0;
		for (PluginDescriptor p : all) {
			List<JsonObject> found = new ArrayList<>();
			List<Integer> methods = new ArrayList<>();
			for (int j = 0; j < p.getNumberOfMethods(); j++) {
				if (!p.getContextType(j).isAssignableFrom(MateContexts.Plugin.class)) {
					continue; // a Swing wizard variant
				}
				JsonObject v = hidden(p) || p.getParameterTypes(j).isEmpty() || BROKEN_HEADLESS.contains(p.getMethodLabel(j))
						? null
						: describeVariant(p, j, produced);
				if (v == null) {
					skipped++;
					continue;
				}
				found.add(v);
				methods.add(j);
			}
			JsonArray variants = disambiguate(p, found, methods);
			runnable += variants.size();
			skipped += found.size() - variants.size();
			if (variants.size() == 0) {
				continue;
			}
			JsonObject o = new JsonObject();
			o.addProperty("name", p.getName());
			o.addProperty("package", packageName(p));
			o.addProperty("adapter", Adapters.class.getName().equals(declaringClass(p)));
			o.addProperty("help", blankToNull(p.getHelp()));
			o.add("categories", strings(p.getCategories()));
			o.add("keywords", strings(p.getKeywords()));
			o.add("variants", variants);
			plugins.add(o);
		}
		JsonObject out = new JsonObject();
		out.add("plugins", plugins);
		out.addProperty("runnable_variants", runnable);
		out.addProperty("skipped_variants", skipped);
		return out;
	}

	/**
	 * ProM labels most variants of a plugin alike; they differ by parameter
	 * types (Petri net / reset net / ...) or by the Java method (Alpha classic /
	 * plus / ...). Give same-labelled variants a suffix naming what differs, drop
	 * exact duplicates, and list variants that need no earlier result first, then
	 * those with fewer parameters.
	 */
	static JsonArray disambiguate(PluginDescriptor p, List<JsonObject> found, List<Integer> methods) {
		Map<String, Integer> labelCount = new HashMap<>();
		for (JsonObject v : found) {
			labelCount.merge(v.get("label").getAsString(), 1, Integer::sum);
		}
		Map<String, Set<String>> sigsPerLabel = new HashMap<>();
		Map<String, Set<String>> namesPerLabel = new HashMap<>();
		List<String> sigs = new ArrayList<>();
		List<String> names = new ArrayList<>();
		for (int i = 0; i < found.size(); i++) {
			String label = found.get(i).get("label").getAsString();
			String sig = signature(found.get(i));
			String name = methodName(p, methods.get(i));
			sigs.add(sig);
			names.add(name);
			sigsPerLabel.computeIfAbsent(label, k -> new HashSet<>()).add(sig);
			namesPerLabel.computeIfAbsent(label, k -> new HashSet<>()).add(String.valueOf(name));
		}
		List<JsonObject> kept = new ArrayList<>();
		Set<String> seen = new HashSet<>();
		for (int i = 0; i < found.size(); i++) {
			JsonObject v = found.get(i);
			String label = v.get("label").getAsString();
			if (labelCount.get(label) > 1) {
				// The method name when it tells the variants apart, else their input types.
				String suffix = null;
				if (namesPerLabel.get(label).size() == labelCount.get(label) && names.get(i) != null) {
					String n = names.get(i).replaceFirst("^(apply|run|execute|mine)(?=[A-Z]|$)", "");
					suffix = n.isEmpty() ? (hasSettingsBean(v) ? "With parameters" : null) : words(n);
				}
				if (suffix == null && sigsPerLabel.get(label).size() > 1) {
					suffix = inputTypes(v);
				}
				if (suffix != null) {
					v.addProperty("label", label + " · " + suffix);
				}
			}
			if (seen.add(v.get("label").getAsString() + "|" + sigs.get(i))) {
				kept.add(v);
			}
		}
		kept.sort(java.util.Comparator.<JsonObject, Boolean>comparing(v -> v.get("needs_results").getAsBoolean())
				.thenComparing(v -> v.getAsJsonArray("params").size())
				.thenComparing(v -> v.get("label").getAsString()).thenComparing(v -> v.get("id").getAsString()));
		JsonArray out = new JsonArray();
		kept.forEach(out::add);
		return out;
	}

	private static boolean hasSettingsBean(JsonObject v) {
		for (JsonElement e : v.getAsJsonArray("params")) {
			JsonObject setting = e.getAsJsonObject().getAsJsonObject("setting");
			if (setting != null && "object".equals(setting.get("type").getAsString())) {
				return true;
			}
		}
		return false;
	}

	private static String signature(JsonObject v) {
		StringBuilder sb = new StringBuilder();
		for (JsonElement e : v.getAsJsonArray("params")) {
			sb.append(e.getAsJsonObject().get("java_type").getAsString()).append(',');
		}
		return sb.toString();
	}

	/** "Reset net, Marking" - the non-setting parameter types of a variant. */
	private static String inputTypes(JsonObject v) {
		List<String> types = new ArrayList<>();
		for (JsonElement e : v.getAsJsonArray("params")) {
			JsonObject param = e.getAsJsonObject();
			if (!"setting".equals(param.get("role").getAsString())) {
				String t = param.get("java_type").getAsString();
				types.add(words(t.substring(Math.max(t.lastIndexOf('.'), t.lastIndexOf('$')) + 1)));
			}
		}
		return types.isEmpty() ? "with settings" : String.join(", ", types);
	}

	/** "applyAlphaPlus" -> "Apply alpha plus". */
	static String words(String camel) {
		String s = camel.replaceAll("([a-z0-9])([A-Z])", "$1 $2").replace('_', ' ').toLowerCase();
		return s.isEmpty() ? s : Character.toUpperCase(s.charAt(0)) + s.substring(1);
	}

	/** The Java method behind variant *j*, or null (ProM keeps the accessor package-private). */
	private static String methodName(PluginDescriptor p, int j) {
		java.lang.reflect.Method method = method(p, j);
		return method == null ? null : method.getName();
	}

	private static java.lang.reflect.Method method(PluginDescriptor p, int j) {
		try {
			java.lang.reflect.Method m = p.getClass().getDeclaredMethod("getMethod", int.class);
			m.setAccessible(true);
			Object method = m.invoke(p, j);
			return method instanceof java.lang.reflect.Method ? (java.lang.reflect.Method) method : null;
		} catch (ReflectiveOperationException | RuntimeException e) {
			return null;
		}
	}

	/**
	 * Plugins MATE never offers: Swing visualizers and editors (they return a
	 * JComponent), and importers / exporters, which read or write files on the
	 * server by path. MATE hands logs and nets over itself.
	 */
	static boolean hidden(PluginDescriptor p) {
		for (Class<?> r : p.getReturnTypes()) {
			if (javax.swing.JComponent.class.isAssignableFrom(r) || java.awt.Component.class.isAssignableFrom(r)) {
				return true;
			}
		}
		if (p.hasAnnotation(UIImportPlugin.class) || p.hasAnnotation(UIExportPlugin.class)) {
			return true;
		}
		String n = p.getName().toLowerCase();
		return n.startsWith("import ") || n.startsWith("open ") || n.startsWith("load ") || n.startsWith("export ")
				|| n.contains("hello world") || n.endsWith("semantics provider") || n.contains("operational support")
				|| n.equals("example provider");
	}

	private static String declaringClass(PluginDescriptor p) {
		String id = p.getID().toString();
		return id.contains(Adapters.class.getName()) ? Adapters.class.getName() : null;
	}

	/** The variant's description, or null if one of its parameters can never be supplied. */
	private static JsonObject describeVariant(PluginDescriptor p, int j, Set<Class<?>> produced) {
		JsonObject v = new JsonObject();
		v.addProperty("id", variantId(p, j));
		v.addProperty("label", p.getMethodLabel(j));
		v.addProperty("help", blankToNull(p.getMethodHelp(j)));
		JsonArray params = new JsonArray();
		List<Class<?>> types = p.getParameterTypes(j);
		List<String> names = p.getParameterNames(j);
		boolean needsResults = false;
		for (int i = 0; i < types.size(); i++) {
			Class<?> t = types.get(i);
			JsonObject param = new JsonObject();
			param.addProperty("name", i < names.size() ? names.get(i) : t.getSimpleName());
			param.addProperty("java_type", t.getName());
			List<String> kinds = Kinds.acceptedBy(t);
			if (!kinds.isEmpty()) {
				param.addProperty("role", "input");
				param.add("kinds", strings(kinds.toArray(new String[0])));
			} else {
				// A type some plugin returns is an earlier result, unless it is form-friendly.
				boolean formFirst = isSimple(t) || t == XEventClassifier.class;
				JsonObject setting = isProduced(t, produced) && !formFirst ? null : settingSchema(t);
				if (setting != null) {
					param.addProperty("role", "setting");
					param.add("setting", setting);
				} else if (isProduced(t, produced)) {
					// e.g. a process tree or heuristics net: an earlier result of this run's session
					param.addProperty("role", "object");
					param.addProperty("type_label", t.getSimpleName());
					needsResults = true;
				} else {
					return null;
				}
			}
			params.add(param);
		}
		v.add("params", params);
		JsonArray returns = new JsonArray();
		List<Class<?>> rtypes = p.getReturnTypes();
		List<String> rnames = p.getReturnNames();
		for (int i = 0; i < rtypes.size(); i++) {
			JsonObject r = new JsonObject();
			r.addProperty("name", i < rnames.size() ? rnames.get(i) : rtypes.get(i).getSimpleName());
			r.addProperty("java_type", rtypes.get(i).getName());
			returns.add(r);
		}
		v.add("returns", returns);
		v.addProperty("needs_results", needsResults);
		return v;
	}

	private static boolean isProduced(Class<?> t, Set<Class<?>> produced) {
		if (t.isPrimitive() || t.isArray() || t.getName().startsWith("java.")) {
			return false;
		}
		for (Class<?> r : produced) {
			if (t.isAssignableFrom(r)) {
				return true;
			}
		}
		return false;
	}

	// ------------------------------------------------------------------ settings

	private static boolean isSimple(Class<?> t) {
		return t.isPrimitive() || t == String.class || Number.class.isAssignableFrom(t) && t.getName().startsWith("java.lang.")
				|| t == Boolean.class || t.isEnum();
	}

	/** Form description of a setting parameter, or null if it cannot be built from a form. */
	static JsonObject settingSchema(Class<?> t) {
		if (t == XEventClassifier.class) {
			JsonObject f = field(Classifiers.Choice.class, Classifiers.Choice.EVENT_NAME);
			f.addProperty("label", "Event classifier");
			return f;
		}
		if (isSimple(t)) {
			return field(t, null);
		}
		Object bean = newBean(t);
		if (bean == null) {
			return null;
		}
		JsonArray fields = new JsonArray();
		for (PropertyDescriptor pd : simpleProperties(t)) {
			JsonObject f = field(pd.getPropertyType(), readQuietly(pd, bean));
			f.addProperty("name", pd.getName());
			fields.add(f);
		}
		JsonObject o = new JsonObject();
		o.addProperty("type", "object");
		o.addProperty("class", t.getSimpleName());
		o.add("fields", fields);
		return o;
	}

	private static JsonObject field(Class<?> t, Object current) {
		if (t == XEventClassifier.class) {
			// The plugin's own default is often null (its Swing dialog fills it in).
			return field(Classifiers.Choice.class, Classifiers.Choice.EVENT_NAME);
		}
		JsonObject f = new JsonObject();
		if (t == boolean.class || t == Boolean.class) {
			f.addProperty("type", "boolean");
		} else if (t == int.class || t == long.class || t == short.class || t == byte.class || t == Integer.class
				|| t == Long.class || t == Short.class || t == Byte.class) {
			f.addProperty("type", "integer");
		} else if (t.isPrimitive() || Number.class.isAssignableFrom(t)) {
			f.addProperty("type", "number");
		} else if (t.isEnum()) {
			f.addProperty("type", "enum");
			JsonArray options = new JsonArray();
			for (Object c : t.getEnumConstants()) {
				options.add(((Enum<?>) c).name());
			}
			f.add("options", options);
		} else {
			f.addProperty("type", "string");
		}
		f.add("default", toJson(current));
		return f;
	}

	private static JsonElement toJson(Object v) {
		if (v == null) {
			return JsonNull.INSTANCE;
		}
		if (v instanceof Boolean) {
			return new JsonPrimitive((Boolean) v);
		}
		if (v instanceof Number) {
			double d = ((Number) v).doubleValue();
			return Double.isFinite(d) ? new JsonPrimitive((Number) v) : JsonNull.INSTANCE;
		}
		if (v instanceof Enum) {
			return new JsonPrimitive(((Enum<?>) v).name());
		}
		return new JsonPrimitive(String.valueOf(v));
	}

	static Object newBean(Class<?> t) {
		if (t.isInterface() || Modifier.isAbstract(t.getModifiers()) || !Modifier.isPublic(t.getModifiers())
				|| t.isArray() || t.getName().startsWith("java.") || Kinds.isExchangeType(t)
				|| !SETTINGS_NAME.matcher(t.getSimpleName()).find()) {
			return null;
		}
		try {
			Constructor<?> c = t.getConstructor();
			Object bean = c.newInstance();
			return simpleProperties(t).isEmpty() ? null : bean;
		} catch (Throwable e) {
			return null;
		}
	}

	static List<PropertyDescriptor> simpleProperties(Class<?> t) {
		List<PropertyDescriptor> out = new ArrayList<>();
		try {
			BeanInfo info = Introspector.getBeanInfo(t, Object.class);
			for (PropertyDescriptor pd : info.getPropertyDescriptors()) {
				Class<?> pt = pd.getPropertyType();
				if (pt != null && pd.getWriteMethod() != null && pd.getReadMethod() != null
						&& (isSimple(pt) || pt == XEventClassifier.class)) {
					out.add(pd);
				}
			}
		} catch (Throwable e) {
			// a bean the introspector chokes on has no form fields
		}
		return out;
	}

	private static Object readQuietly(PropertyDescriptor pd, Object bean) {
		try {
			return pd.getReadMethod().invoke(bean);
		} catch (Throwable e) {
			return null;
		}
	}

	/** Build the Java value of a setting parameter from its form value. */
	static Object buildSetting(Class<?> t, JsonElement value) throws Exception {
		if (t == XEventClassifier.class) {
			return Classifiers.of((Classifiers.Choice) simpleValue(Classifiers.Choice.class, value));
		}
		if (isSimple(t)) {
			return simpleValue(t, value);
		}
		Object bean = newBean(t);
		if (bean == null) {
			throw new IllegalArgumentException(t.getSimpleName() + " cannot be built from settings.");
		}
		JsonObject given = value != null && value.isJsonObject() ? value.getAsJsonObject() : new JsonObject();
		for (PropertyDescriptor pd : simpleProperties(t)) {
			JsonElement v = given.get(pd.getName());
			Method w = pd.getWriteMethod();
			if (pd.getPropertyType() == XEventClassifier.class) {
				if (v != null && !v.isJsonNull() || pd.getReadMethod().invoke(bean) == null) {
					w.invoke(bean, Classifiers.of((Classifiers.Choice) simpleValue(Classifiers.Choice.class, v)));
				}
				continue;
			}
			if (v == null || v.isJsonNull()) {
				continue;
			}
			w.invoke(bean, simpleValue(pd.getPropertyType(), v));
		}
		return bean;
	}

	@SuppressWarnings({ "unchecked", "rawtypes" })
	private static Object simpleValue(Class<?> t, JsonElement v) {
		boolean missing = v == null || v.isJsonNull();
		if (t == String.class) {
			return missing ? null : v.getAsString();
		}
		if (t.isEnum()) {
			if (missing) {
				return t.getEnumConstants()[0];
			}
			return Enum.valueOf((Class<Enum>) t, v.getAsString());
		}
		if (t == boolean.class || t == Boolean.class) {
			return !missing && v.getAsBoolean();
		}
		if (missing) {
			if (!t.isPrimitive()) {
				return null;
			}
			v = new JsonPrimitive(0);
		}
		if (t == int.class || t == Integer.class) {
			return v.getAsInt();
		}
		if (t == long.class || t == Long.class) {
			return v.getAsLong();
		}
		if (t == short.class || t == Short.class) {
			return v.getAsShort();
		}
		if (t == byte.class || t == Byte.class) {
			return v.getAsByte();
		}
		if (t == float.class || t == Float.class) {
			return v.getAsFloat();
		}
		if (t == double.class || t == Double.class) {
			return v.getAsDouble();
		}
		if (t == char.class || t == Character.class) {
			return v.getAsString().isEmpty() ? '\0' : v.getAsString().charAt(0);
		}
		throw new IllegalArgumentException("Unsupported setting type " + t.getName());
	}

	// ------------------------------------------------------------------ helpers

	private static String packageName(PluginDescriptor p) {
		PackageDescriptor pack = p.getPackage();
		if (pack != null) {
			return pack.getName();
		}
		try {
			URL url = p.getURL();
			java.lang.reflect.Method m = method(p, 0);
			if (url == null && m != null && m.getDeclaringClass().getProtectionDomain().getCodeSource() != null) {
				url = m.getDeclaringClass().getProtectionDomain().getCodeSource().getLocation();
			}
			if (url != null) {
				String path = url.getPath();
				int bang = path.indexOf("!/");
				if (bang >= 0) {
					path = path.substring(0, bang);
				}
				String file = path.substring(path.lastIndexOf('/') + 1);
				return file.replaceAll("(-latest)?\\.jar$", "");
			}
		} catch (Throwable e) {
			// fall through
		}
		return null;
	}

	private static String blankToNull(String s) {
		return s == null || s.trim().isEmpty() ? null : s.trim();
	}

	private static JsonArray strings(String[] values) {
		JsonArray a = new JsonArray();
		if (values != null) {
			for (String s : values) {
				if (s != null && !s.trim().isEmpty()) {
					a.add(s.trim());
				}
			}
		}
		return a;
	}
}
