package org.mate.prom;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.io.PrintWriter;
import java.io.StringWriter;
import java.net.InetSocketAddress;
import java.net.URLDecoder;
import java.nio.charset.StandardCharsets;
import java.nio.file.DirectoryStream;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.nio.file.StandardCopyOption;
import java.security.MessageDigest;
import java.util.ArrayList;
import java.util.Enumeration;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.TreeMap;
import java.util.UUID;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.Executors;
import java.util.concurrent.FutureTask;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.regex.Pattern;
import java.util.zip.ZipEntry;
import java.util.zip.ZipException;
import java.util.zip.ZipFile;

import org.processmining.acceptingpetrinet.models.impl.AcceptingPetriNetFactory;
import org.processmining.framework.boot.Boot;
import org.processmining.framework.plugin.PluginContext;
import org.processmining.framework.plugin.PluginDescriptor;
import org.processmining.framework.plugin.PluginExecutionResult;
import org.processmining.framework.plugin.annotations.Bootable;
import org.processmining.framework.plugin.annotations.Plugin;
import org.processmining.framework.util.CommandLineArgumentList;
import org.processmining.models.graphbased.directed.petrinet.Petrinet;
import org.processmining.models.semantics.petrinet.Marking;

import com.google.gson.Gson;
import com.google.gson.JsonArray;
import com.google.gson.JsonElement;
import com.google.gson.JsonObject;
import com.google.gson.JsonParser;
import com.sun.net.httpserver.HttpExchange;
import com.sun.net.httpserver.HttpServer;

/**
 * mate-prom: ProM 6 behind a small HTTP API, for MATE's ProM Bridge module.
 *
 * <pre>
 * GET    /health                              status, plugin counts
 * GET    /plugins                             catalog of headless plugin variants
 * POST   /sessions/{sid}/objects?kind=&name=  import an XES log or PNML net (raw body)
 * POST   /sessions/{sid}/run                  run a plugin variant, JSON body
 * GET    /sessions/{sid}/objects/{key}/export?run= exchange file (XES / PNML) of a result
 * GET    /sessions/{sid}/objects/{key}       does the object still exist (kind, types)
 * DELETE /sessions/{sid}/objects/{key}       drop one object
 * POST   /sessions/{sid}/cancel?run=          cancel one run (without run: all), keep the objects
 * DELETE /sessions/{sid}                      cancel what runs and drop every object
 * GET    /extensions                          uploaded plugin jars, whether a restart is due
 * PUT    /extensions/{name}                   upload a .jar, or a .zip of jars (raw body)
 * DELETE /extensions/{name}                   remove an uploaded jar
 * POST   /restart                             exit, so the supervisor starts a fresh engine
 * </pre>
 *
 * A session is the ProM workspace of one MATE user and log: it holds the
 * imported inputs and every result, so a later run can take an earlier result
 * that has no file format (a process tree, a heuristics net). Sessions live in
 * memory only, keep at most MATE_PROM_MAX_OBJECTS_PER_SESSION objects and
 * expire when idle, so the sidecar never keeps user data for long. When MATE_PROM_TOKEN is set, every request must
 * carry it in the X-Mate-Prom-Token header.
 */
public class Server {

	private static final Gson GSON = new Gson();
	private static final Pattern SAFE_ID = Pattern.compile("[A-Za-z0-9_-]{1,64}");
	private static final long SESSION_IDLE_MS = TimeUnit.MINUTES.toMillis(
			Long.parseLong(env("MATE_PROM_SESSION_IDLE_MINUTES", "120")));
	private static final long MAX_UPLOAD_BYTES = 1024L * 1024 * 1024;
	private static final int MAX_OBJECTS = Integer.parseInt(env("MATE_PROM_MAX_OBJECTS_PER_SESSION", "300"));

	private final MateContexts.Global global = new MateContexts.Global();
	private final Map<String, Session> sessions = new ConcurrentHashMap<>();
	private final String token = env("MATE_PROM_TOKEN", "");
	private volatile String catalogJson;
	private JsonObject healthInfo;
	private static final Pattern EXT_NAME = Pattern.compile("[A-Za-z0-9][A-Za-z0-9._+-]{0,120}\\.(jar|zip)");
	private static final long MAX_EXTENSION_BYTES = 200L * 1024 * 1024;
	// Uploaded plugin jars; start.sh puts them on the class path, so they load at the next start.
	private final Path extDir = Paths.get(env("MATE_PROM_EXTENSIONS_DIR", "extensions"));
	private Map<String, Long> bootExtensions;
	private final ScheduledExecutorService sweeper = Executors.newSingleThreadScheduledExecutor();
	private static final java.io.PrintStream LOG = System.out;
	/** Above this share of the heap, idle sessions are dropped before a new object comes in. */
	private static final double HEAP_TIGHT = 0.7;
	private static final int STOP_GRACE_S = 10;
	/** ProM's PNML writer takes hours for a net of tens of thousands of nodes. */
	private static final int EXPORT_TIMEOUT_S = 60;

	/** One plugin run or export. Every thread it starts belongs to its thread group. */
	final class Run {
		final ThreadGroup group = new ThreadGroup("mate-run");
		final MateContexts.Plugin context;
		volatile FutureTask<?> task;

		Run(String label) {
			group.setDaemon(true); // gone with its last thread
			context = global.runContext(label, group);
		}

		/** Ask the plugin to stop; most ProM plugins never look, so after a grace period end its threads. */
		void stop() {
			if (task != null) {
				task.cancel(true);
			}
			group.interrupt();
			sweeper.schedule(() -> kill(10), STOP_GRACE_S, TimeUnit.SECONDS);
			try {
				context.getProgress().cancel();
			} catch (NullPointerException e) {
				// ProM's progress knows no plugin: an export, or a run that has not begun.
			}
		}

		// Thread.stop is unsafe for locks the plugin shares with others, but the alternative is a
		// core and its memory lost until the engine restarts. Java 8 only, like ProM 6.
		// Waiting threads cost no core and are left alone: they are the run's idle pool threads,
		// which end by themselves within a minute.
		@SuppressWarnings("deprecation")
		private void kill(int attempts) {
			Thread[] threads = new Thread[group.activeCount() + 16];
			boolean busy = false;
			for (int i = group.enumerate(threads) - 1; i >= 0; i--) {
				if (threads[i].getState() == Thread.State.RUNNABLE) {
					busy = true;
					if (attempts > 0) {
						threads[i].stop();
					}
				}
			}
			if (busy && attempts == 0) {
				LOG.println("[mate-prom] a stopped plugin run could not be ended: " + context.getLabel());
			} else if (busy) {
				sweeper.schedule(() -> kill(attempts - 1), 2, TimeUnit.SECONDS);
			}
		}
	}

	static final class Session {
		// Insertion-ordered, so the oldest objects go first when a session is full.
		final Map<String, Object> objects = java.util.Collections.synchronizedMap(new java.util.LinkedHashMap<>());
		final Map<String, Run> running = new ConcurrentHashMap<>();
		/** Imports under way: reading a large log takes minutes, and no run shows it. */
		final AtomicInteger importing = new AtomicInteger();
		volatile long lastUsed = System.currentTimeMillis();

		boolean idleSince(long time) {
			return running.isEmpty() && importing.get() == 0 && lastUsed <= time;
		}

		void put(String key, Object value) {
			synchronized (objects) {
				objects.put(key, value);
				java.util.Iterator<String> it = objects.keySet().iterator();
				while (objects.size() > MAX_OBJECTS && it.hasNext()) {
					it.next();
					it.remove();
				}
			}
		}

		/** Stop one run, or every run when {@code id} is null. */
		void cancel(String id) {
			for (Map.Entry<String, Run> e : running.entrySet()) {
				if (id == null || id.equals(e.getKey())) {
					e.getValue().stop();
				}
			}
		}
	}

	@Plugin(name = "MATE ProM server", parameterLabels = {}, returnLabels = {}, returnTypes = {}, userAccessible = false)
	@Bootable
	public Object main(CommandLineArgumentList args) throws Exception {
		int port = Integer.parseInt(env("MATE_PROM_PORT", "8095"));
		String bind = env("MATE_PROM_BIND", "0.0.0.0");
		catalogJson = GSON.toJson(Catalog.describe(global.getPluginManager()));
		JsonObject catalog = JsonParser.parseString(catalogJson).getAsJsonObject();
		healthInfo = new JsonObject();
		healthInfo.addProperty("plugins", catalog.getAsJsonArray("plugins").size());
		healthInfo.addProperty("runnable_variants", catalog.get("runnable_variants").getAsInt());
		healthInfo.addProperty("catalog_hash", sha256(catalogJson));
		Files.createDirectories(extDir);
		bootExtensions = extensionFiles();

		// ProM ends its tasks on Swing's event thread, which belongs to the thread group that first
		// needs it. That must not be a run's group: stopping the run would stop it for everybody.
		java.awt.EventQueue.invokeAndWait(() -> {
		});

		HttpServer http = HttpServer.create(new InetSocketAddress(bind, port), 0);
		http.createContext("/", this::handle);
		// A run holds its request thread until it ends; a fixed pool would leave none for /health and cancel.
		http.setExecutor(Executors.newCachedThreadPool());
		http.start();

		sweeper.scheduleAtFixedRate(this::expireSessions, 1, 1, TimeUnit.MINUTES);
		Files.deleteIfExists(extDir.resolve(".booting")); // start.sh: this start succeeded
		LOG.println("[mate-prom] listening on " + bind + ":" + port);
		// Plugins print whole models, activity names included: user data has no place in the service log.
		System.setOut(new java.io.PrintStream(new OutputStream() {
			@Override
			public void write(int b) {
			}

			@Override
			public void write(byte[] b, int off, int len) {
			}
		}));
		return null;
	}

	private void expireSessions() {
		long since = System.currentTimeMillis() - SESSION_IDLE_MS;
		sessions.entrySet().removeIf(e -> {
			boolean idle = e.getValue().idleSince(since);
			if (idle) {
				LOG.println("[mate-prom] expired idle session " + e.getKey());
			}
			return idle;
		});
	}

	// ------------------------------------------------------------------ routing

	private void handle(HttpExchange ex) throws IOException {
		try {
			if (!token.isEmpty() && !constantTimeEquals(token, ex.getRequestHeaders().getFirst("X-Mate-Prom-Token"))) {
				sendJson(ex, 401, error("Missing or wrong X-Mate-Prom-Token."));
				return;
			}
			String method = ex.getRequestMethod();
			String[] parts = ex.getRequestURI().getPath().replaceAll("^/+|/+$", "").split("/");
			if (parts.length == 1 && "health".equals(parts[0]) && "GET".equals(method)) {
				health(ex);
			} else if (parts.length == 1 && "plugins".equals(parts[0]) && "GET".equals(method)) {
				send(ex, 200, "application/json", catalogJson.getBytes(StandardCharsets.UTF_8));
			} else if (parts.length == 1 && "extensions".equals(parts[0]) && "GET".equals(method)) {
				sendJson(ex, 200, extensions());
			} else if (parts.length == 2 && "extensions".equals(parts[0]) && "PUT".equals(method)) {
				installExtension(ex, extName(parts[1]));
			} else if (parts.length == 2 && "extensions".equals(parts[0]) && "DELETE".equals(method)) {
				removeExtension(ex, extName(parts[1]));
			} else if (parts.length == 1 && "restart".equals(parts[0]) && "POST".equals(method)) {
				restart(ex);
			} else if (parts.length >= 2 && "sessions".equals(parts[0])) {
				String sid = safeId(parts[1]);
				if (parts.length == 2 && "DELETE".equals(method)) {
					dropSession(ex, sid);
				} else if (parts.length == 3 && "objects".equals(parts[2]) && "POST".equals(method)) {
					importObject(ex, session(sid));
				} else if (parts.length == 3 && "run".equals(parts[2]) && "POST".equals(method)) {
					run(ex, session(sid));
				} else if (parts.length == 3 && "cancel".equals(parts[2]) && "POST".equals(method)) {
					Session s = sessions.get(sid);
					if (s != null) {
						s.cancel(query(ex).get("run"));
					}
					JsonObject o = new JsonObject();
					o.addProperty("cancelled", s != null);
					sendJson(ex, 200, o);
				} else if (parts.length == 4 && "objects".equals(parts[2]) && "GET".equals(method)) {
					Object obj = existingSession(sid).objects.get(safeId(parts[3]));
					if (obj == null) {
						throw new ClientError(404, "No such object.");
					}
					JsonObject o = new JsonObject();
					o.addProperty("kind", Kinds.of(obj));
					o.add("types", typeClosure(obj));
					sendJson(ex, 200, o);
				} else if (parts.length == 4 && "objects".equals(parts[2]) && "DELETE".equals(method)) {
					Session s = sessions.get(sid);
					JsonObject o = new JsonObject();
					o.addProperty("dropped", s != null && s.objects.remove(safeId(parts[3])) != null);
					sendJson(ex, 200, o);
				} else if (parts.length == 5 && "objects".equals(parts[2]) && "export".equals(parts[4])
						&& "GET".equals(method)) {
					export(ex, existingSession(sid), safeId(parts[3]));
				} else {
					sendJson(ex, 404, error("No such route."));
				}
			} else {
				sendJson(ex, 404, error("No such route."));
			}
		} catch (ClientError e) {
			sendJson(ex, e.status, error(e.getMessage()));
		} catch (Throwable e) {
			e.printStackTrace();
			JsonObject body = error(String.valueOf(e.getMessage() == null ? e : e.getMessage()));
			body.addProperty("trace", trace(e));
			sendJson(ex, 500, body);
		} finally {
			ex.close();
		}
	}

	private void health(HttpExchange ex) throws IOException {
		JsonObject o = new JsonObject();
		o.addProperty("status", "ok");
		o.addProperty("java", System.getProperty("java.version"));
		o.addProperty("sessions", sessions.size());
		for (Map.Entry<String, JsonElement> e : healthInfo.entrySet()) {
			o.add(e.getKey(), e.getValue());
		}
		sendJson(ex, 200, o);
	}

	// ------------------------------------------------------------------ extensions

	private Map<String, Long> extensionFiles() throws IOException {
		Map<String, Long> out = new TreeMap<>();
		try (DirectoryStream<Path> ds = Files.newDirectoryStream(extDir, "*.jar")) {
			for (Path f : ds) {
				out.put(f.getFileName().toString(), Files.size(f));
			}
		}
		return out;
	}

	private JsonObject extensions() throws IOException {
		JsonObject o = new JsonObject();
		JsonArray files = new JsonArray();
		Map<String, Long> now = extensionFiles();
		for (Map.Entry<String, Long> e : now.entrySet()) {
			JsonObject f = new JsonObject();
			f.addProperty("name", e.getKey());
			f.addProperty("size", e.getValue());
			f.addProperty("loaded", e.getValue().equals(bootExtensions.get(e.getKey())));
			files.add(f);
		}
		o.add("files", files);
		JsonArray disabled = new JsonArray();
		Path dis = extDir.resolve("disabled");
		if (Files.isDirectory(dis)) {
			try (DirectoryStream<Path> ds = Files.newDirectoryStream(dis, "*.jar")) {
				for (Path f : ds) {
					disabled.add(f.getFileName().toString());
				}
			}
		}
		o.add("disabled", disabled);
		o.addProperty("restart_needed", !now.equals(bootExtensions));
		o.addProperty("supervised", !env("MATE_PROM_SUPERVISED", "").isEmpty());
		return o;
	}

	private static String extName(String name) throws ClientError {
		if (!EXT_NAME.matcher(name).matches()) {
			throw new ClientError(400, "File names may contain letters, digits and . _ + - and must end in .jar or .zip.");
		}
		return name;
	}

	/** A .jar is stored as is; of a .zip (a ProM package download) every .jar inside is stored. */
	private void installExtension(HttpExchange ex, String name) throws Exception {
		byte[] data = readAll(ex.getRequestBody(), MAX_EXTENSION_BYTES);
		Path tmp = Files.createTempDirectory(extDir, ".upload-");
		try {
			Path upload = Files.write(tmp.resolve(name), data);
			List<Path> jars = name.endsWith(".jar") ? java.util.Collections.singletonList(upload) : unpackJars(upload, tmp);
			for (Path jar : jars) {
				String jarName = jar.getFileName().toString();
				checkJar(jar);
				if (Files.exists(Paths.get("packages", jarName)) || Files.exists(Paths.get("lib", jarName))) {
					throw new ClientError(409, jarName + " already ships with the engine.");
				}
			}
			JsonArray installed = new JsonArray();
			for (Path jar : jars) {
				String jarName = jar.getFileName().toString();
				Files.move(jar, extDir.resolve(jarName), StandardCopyOption.REPLACE_EXISTING, StandardCopyOption.ATOMIC_MOVE);
				Files.deleteIfExists(extDir.resolve("disabled").resolve(jarName));
				installed.add(jarName);
			}
			JsonObject o = extensions();
			o.add("installed", installed);
			sendJson(ex, 200, o);
		} finally {
			try (DirectoryStream<Path> left = Files.newDirectoryStream(tmp)) {
				for (Path f : left) {
					Files.delete(f);
				}
			}
			Files.delete(tmp);
		}
	}

	/** The jars of a .zip, flat in {@code dir}. Together they may not unpack to more than one upload may weigh. */
	private static List<Path> unpackJars(Path zip, Path dir) throws ClientError, IOException {
		Map<String, Path> jars = new TreeMap<>();
		long left = MAX_EXTENSION_BYTES;
		try (ZipFile z = new ZipFile(zip.toFile())) {
			for (Enumeration<? extends ZipEntry> en = z.entries(); en.hasMoreElements();) {
				ZipEntry e = en.nextElement();
				String base = e.getName().substring(e.getName().lastIndexOf('/') + 1);
				if (!e.isDirectory() && base.endsWith(".jar")) {
					byte[] data;
					try {
						data = readAll(z.getInputStream(e), left);
					} catch (ClientError tooLarge) {
						throw new ClientError(413, "The archive unpacks to more than " + (MAX_EXTENSION_BYTES >> 20) + " MB.");
					}
					left -= data.length;
					jars.put(base, Files.write(dir.resolve(extName(base)), data));
				}
			}
		} catch (ZipException | IllegalArgumentException e) {
			throw new ClientError(422, zip.getFileName() + " is not a valid .zip archive.");
		}
		if (jars.isEmpty()) {
			throw new ClientError(422, zip.getFileName() + " contains no .jar file.");
		}
		return new ArrayList<>(jars.values());
	}

	/** Reads only the table of contents, so a jar that would unpack to terabytes costs nothing. */
	private static void checkJar(Path jar) throws ClientError, IOException {
		try (ZipFile z = new ZipFile(jar.toFile())) {
			for (Enumeration<? extends ZipEntry> en = z.entries(); en.hasMoreElements();) {
				if (en.nextElement().getName().endsWith(".class")) {
					return;
				}
			}
		} catch (ZipException | IllegalArgumentException e) {
			throw new ClientError(422, jar.getFileName() + " is not a valid .jar file.");
		}
		throw new ClientError(422, jar.getFileName() + " contains no Java classes.");
	}

	private void removeExtension(HttpExchange ex, String name) throws Exception {
		boolean removed = Files.deleteIfExists(extDir.resolve(name))
				| Files.deleteIfExists(extDir.resolve("disabled").resolve(name));
		if (!removed) {
			throw new ClientError(404, "No such extension.");
		}
		sendJson(ex, 200, extensions());
	}

	private void restart(HttpExchange ex) throws Exception {
		if (env("MATE_PROM_SUPERVISED", "").isEmpty()) {
			throw new ClientError(409, "This engine runs without a supervisor (start.sh under run-local.sh or Docker's restart policy); restart it by hand.");
		}
		JsonObject o = new JsonObject();
		o.addProperty("restarting", true);
		sendJson(ex, 200, o);
		LOG.println("[mate-prom] restart requested");
		Thread t = new Thread(() -> {
			try {
				Thread.sleep(500);
			} catch (InterruptedException ignored) {
				// exit anyway
			}
			System.exit(75);
		});
		t.start();
	}

	// ------------------------------------------------------------------ sessions

	private Session session(String sid) {
		// In one step, so that `freeMemory` cannot drop the session in between.
		return sessions.compute(sid, (k, known) -> {
			Session s = known == null ? new Session() : known;
			s.lastUsed = System.currentTimeMillis();
			return s;
		});
	}

	private Session existingSession(String sid) throws ClientError {
		Session s = sessions.get(sid);
		if (s == null) {
			throw new ClientError(404, "No such session.");
		}
		s.lastUsed = System.currentTimeMillis();
		return s;
	}

	private void dropSession(HttpExchange ex, String sid) throws IOException {
		Session s = sessions.remove(sid);
		if (s != null) {
			s.cancel(null);
			s.objects.clear();
		}
		JsonObject o = new JsonObject();
		o.addProperty("dropped", s != null);
		sendJson(ex, 200, o);
	}

	/** Short of memory, drop the sessions idle longest: MATE imports logs and nets again when needed. */
	private void freeMemory() {
		// A session used within the minute may be between its import and its run.
		long recent = System.currentTimeMillis() - 60_000;
		List<Map.Entry<String, Session>> idle = null;
		while (heapUsed() > HEAP_TIGHT) {
			if (idle == null) {
				System.gc(); // the share counts garbage too
				idle = new ArrayList<>(sessions.entrySet());
				idle.removeIf(e -> !e.getValue().idleSince(recent));
				idle.sort((a, b) -> Long.compare(a.getValue().lastUsed, b.getValue().lastUsed));
				continue;
			}
			if (idle.isEmpty()) {
				return;
			}
			String sid = idle.remove(0).getKey();
			// Asked again: collecting garbage takes seconds, and the session may be in use by now.
			if (sessions.computeIfPresent(sid, (k, s) -> s.idleSince(recent) ? null : s) == null) {
				LOG.println("[mate-prom] short of memory: dropped idle session " + sid);
				System.gc();
			}
		}
	}

	private static double heapUsed() {
		Runtime r = Runtime.getRuntime();
		return (r.totalMemory() - r.freeMemory()) / (double) r.maxMemory();
	}

	private void importObject(HttpExchange ex, Session s) throws Exception {
		s.importing.incrementAndGet();
		try {
			importInto(ex, s);
		} finally {
			s.lastUsed = System.currentTimeMillis();
			s.importing.decrementAndGet();
		}
	}

	private void importInto(HttpExchange ex, Session s) throws Exception {
		Map<String, String> q = query(ex);
		String kind = q.getOrDefault("kind", "");
		String name = q.getOrDefault("name", "");
		byte[] data = readAll(ex.getRequestBody(), MAX_UPLOAD_BYTES);
		freeMemory();
		PluginContext ctx = global.runContext("MATE import", Thread.currentThread().getThreadGroup());
		Object obj;
		try {
			obj = Views.importObject(ctx, kind, name, new java.io.ByteArrayInputStream(data));
		} catch (IllegalArgumentException e) {
			throw new ClientError(400, e.getMessage());
		} catch (Exception e) {
			throw new ClientError(422, "The file could not be read as " + kind + ": " + e.getMessage());
		}
		String key = newKey();
		s.put(key, obj);
		JsonObject o = new JsonObject();
		o.addProperty("key", key);
		o.addProperty("kind", Kinds.of(obj));
		sendJson(ex, 200, o);
	}

	private void export(HttpExchange ex, Session s, String key) throws Exception {
		Object obj = s.objects.get(key);
		if (obj == null) {
			throw new ClientError(404, "No such object.");
		}
		if (Views.exportSuffix(obj) == null) {
			throw new ClientError(400, "This result has no exchange format.");
		}
		Run run = new Run("MATE export");
		byte[] data = execute(s, query(ex).get("run"), run, () -> Views.export(run.context, obj), EXPORT_TIMEOUT_S,
				"The export");
		send(ex, 200, "application/octet-stream", data);
	}

	/** Do {@code work} in the thread group of {@code run}, where a cancel or the time limit can end it. */
	private <T> T execute(Session s, String id, Run run, java.util.concurrent.Callable<T> work, long timeoutS,
			String what) throws Exception {
		String runId = id == null ? newKey() : safeId(id);
		FutureTask<T> task = new FutureTask<>(work);
		run.task = task;
		s.running.put(runId, run);
		try {
			Thread thread = new Thread(run.group, task, "mate-run");
			thread.setDaemon(true);
			thread.start();
			return task.get(timeoutS, TimeUnit.SECONDS);
		} catch (TimeoutException e) {
			run.stop();
			throw new ClientError(504, what + " did not finish within " + timeoutS + " s and was stopped.");
		} catch (java.util.concurrent.CancellationException e) {
			throw new ClientError(409, "The run was cancelled.");
		} finally {
			s.running.remove(runId);
			s.lastUsed = System.currentTimeMillis();
		}
	}

	// ------------------------------------------------------------------ run

	private void run(HttpExchange ex, Session s) throws Exception {
		JsonObject req = JsonParser
				.parseString(new String(readAll(ex.getRequestBody(), 16 * 1024 * 1024), StandardCharsets.UTF_8))
				.getAsJsonObject();
		String variant = req.get("variant").getAsString();
		JsonArray inputs = req.has("inputs") ? req.getAsJsonArray("inputs") : new JsonArray();
		long timeoutS = req.has("timeout_seconds") ? req.get("timeout_seconds").getAsLong() : 1800;

		int hash = variant.lastIndexOf('#');
		if (hash < 0) {
			throw new ClientError(400, "Malformed variant id.");
		}
		PluginDescriptor plugin = global.getPluginManager().getPlugin(variant.substring(0, hash));
		int found = plugin == null ? -1 : plugin.getNumberOfMethods() - 1;
		while (found >= 0 && !variant.equals(Catalog.variantId(plugin, found))) {
			found--;
		}
		int method = found;
		if (method < 0 || !plugin.getContextType(method).isAssignableFrom(MateContexts.Plugin.class)) {
			throw new ClientError(404, "This plugin is not installed in mate-prom.");
		}
		List<Class<?>> types = plugin.getParameterTypes(method);
		if (inputs.size() != types.size()) {
			throw new ClientError(400, "The plugin takes " + types.size() + " parameters, got " + inputs.size() + ".");
		}
		Object[] args = new Object[types.size()];
		for (int i = 0; i < types.size(); i++) {
			args[i] = argument(s, types.get(i), inputs.get(i).getAsJsonObject(), i);
		}

		Run run = new Run("MATE: " + plugin.getName());
		long started = System.currentTimeMillis();
		Object[] results;
		try {
			results = execute(s, req.has("run_id") ? req.get("run_id").getAsString() : null, run, () -> {
				PluginExecutionResult result = plugin.invoke(method, run.context, args);
				result.synchronize();
				return result.getResults();
			}, timeoutS, "The plugin");
		} catch (ExecutionException e) {
			Throwable cause = rootCause(e);
			JsonObject body = error(plugin.getName() + " failed: " + (cause.getMessage() == null ? cause : cause.getMessage()));
			body.addProperty("trace", trace(cause));
			sendJson(ex, 422, body);
			return;
		}

		JsonObject out = new JsonObject();
		out.addProperty("seconds", (System.currentTimeMillis() - started) / 1000.0);
		out.add("outputs", outputs(s, plugin, results));
		sendJson(ex, 200, out);
	}

	private Object argument(Session s, Class<?> type, JsonObject input, int index) throws Exception {
		if (input.has("key")) {
			Object obj = s.objects.get(input.get("key").getAsString());
			if (obj == null) {
				throw new ClientError(400, "Parameter " + (index + 1) + " refers to an object that no longer exists.");
			}
			try {
				return Kinds.coerce(obj, type);
			} catch (IllegalArgumentException e) {
				throw new ClientError(400, "Parameter " + (index + 1) + ": " + e.getMessage());
			}
		}
		try {
			return Catalog.buildSetting(type, input.get("value"));
		} catch (IllegalArgumentException e) {
			throw new ClientError(400, "Parameter " + (index + 1) + ": " + e.getMessage());
		}
	}

	/**
	 * Store and describe the results. A Petri net returned together with its
	 * markings (Alpha Miner, Heuristics Miner, ...) is merged into one accepting
	 * Petri net, so it draws with tokens and exports as one PNML file.
	 */
	private JsonArray outputs(Session s, PluginDescriptor plugin, Object[] results) {
		List<String> names = plugin.getReturnNames();
		List<Object> objects = new ArrayList<>();
		List<String> labels = new ArrayList<>();
		Petrinet net = null;
		List<Marking> markings = new ArrayList<>();
		for (int i = 0; i < results.length; i++) {
			Object r = results[i];
			if (r instanceof Petrinet && net == null) {
				net = (Petrinet) r;
			} else if (r instanceof Marking) {
				markings.add((Marking) r);
				continue;
			}
			objects.add(r);
			labels.add(i < names.size() ? names.get(i) : "Result " + (i + 1));
		}
		if (net != null && !markings.isEmpty()) {
			int at = objects.indexOf(net);
			Marking initial = markings.get(0);
			Marking[] finals = markings.size() > 1 ? markings.subList(1, markings.size()).toArray(new Marking[0])
					: new Marking[0];
			objects.set(at, AcceptingPetriNetFactory.createAcceptingPetriNet(net, initial, finals));
		}
		JsonArray out = new JsonArray();
		for (int i = 0; i < objects.size(); i++) {
			Object o = objects.get(i);
			String key = newKey();
			if (o != null) {
				s.put(key, o);
			}
			JsonObject d = new JsonObject();
			d.addProperty("key", o == null ? null : key);
			d.addProperty("label", labels.get(i));
			d.addProperty("kind", Kinds.of(o));
			d.addProperty("java_type", o == null ? null : o.getClass().getName());
			d.addProperty("export_suffix", o == null ? null : Views.exportSuffix(o));
			d.add("types", typeClosure(o));
			d.add("view", Views.view(o));
			out.add(d);
		}
		return out;
	}

	// ------------------------------------------------------------------ helpers

	/** Every class and interface {@code o} is an instance of: what it can be passed as. */
	private static JsonArray typeClosure(Object o) {
		JsonArray out = new JsonArray();
		if (o == null) {
			return out;
		}
		java.util.Set<String> seen = new java.util.LinkedHashSet<>();
		java.util.Deque<Class<?>> todo = new java.util.ArrayDeque<>();
		todo.add(o.getClass());
		while (!todo.isEmpty()) {
			Class<?> c = todo.poll();
			if (c == Object.class || !seen.add(c.getName())) {
				continue;
			}
			if (c.getSuperclass() != null) {
				todo.add(c.getSuperclass());
			}
			todo.addAll(java.util.Arrays.asList(c.getInterfaces()));
		}
		for (String n : seen) {
			out.add(n);
		}
		return out;
	}

	static final class ClientError extends Exception {
		private static final long serialVersionUID = 1L;
		final int status;

		ClientError(int status, String message) {
			super(message);
			this.status = status;
		}
	}

	private static String safeId(String id) throws ClientError {
		if (!SAFE_ID.matcher(id).matches()) {
			throw new ClientError(400, "Invalid id.");
		}
		return id;
	}

	private static String newKey() {
		return UUID.randomUUID().toString().replace("-", "");
	}

	private static Throwable rootCause(Throwable e) {
		Throwable c = e;
		while (c.getCause() != null && c.getCause() != c) {
			c = c.getCause();
		}
		return c;
	}

	private static JsonObject error(String message) {
		JsonObject o = new JsonObject();
		o.addProperty("error", message);
		return o;
	}

	private static String trace(Throwable e) {
		StringWriter w = new StringWriter();
		e.printStackTrace(new PrintWriter(w));
		String t = w.toString();
		return t.length() > 8000 ? t.substring(0, 8000) : t;
	}

	private static Map<String, String> query(HttpExchange ex) throws IOException {
		Map<String, String> out = new HashMap<>();
		String q = ex.getRequestURI().getRawQuery();
		if (q == null) {
			return out;
		}
		for (String pair : q.split("&")) {
			int eq = pair.indexOf('=');
			if (eq > 0) {
				out.put(URLDecoder.decode(pair.substring(0, eq), "UTF-8"),
						URLDecoder.decode(pair.substring(eq + 1), "UTF-8"));
			}
		}
		return out;
	}

	private static byte[] readAll(InputStream in, long limit) throws IOException, ClientError {
		ByteArrayOutputStream out = new ByteArrayOutputStream();
		byte[] buf = new byte[1 << 16];
		long total = 0;
		int n;
		while ((n = in.read(buf)) > 0) {
			total += n;
			if (total > limit) {
				throw new ClientError(413, "Too large: the limit is " + (limit >> 20) + " MB.");
			}
			out.write(buf, 0, n);
		}
		return out.toByteArray();
	}

	private static void sendJson(HttpExchange ex, int status, JsonElement body) throws IOException {
		send(ex, status, "application/json", GSON.toJson(body).getBytes(StandardCharsets.UTF_8));
	}

	private static void send(HttpExchange ex, int status, String type, byte[] body) throws IOException {
		ex.getResponseHeaders().set("Content-Type", type);
		ex.sendResponseHeaders(status, body.length == 0 ? -1 : body.length);
		if (body.length > 0) {
			try (OutputStream os = ex.getResponseBody()) {
				os.write(body);
			}
		}
	}

	private static boolean constantTimeEquals(String expected, String given) {
		if (given == null) {
			return false;
		}
		return MessageDigest.isEqual(expected.getBytes(StandardCharsets.UTF_8), given.getBytes(StandardCharsets.UTF_8));
	}

	static String sha256(String s) {
		try {
			byte[] d = MessageDigest.getInstance("SHA-256").digest(s.getBytes(StandardCharsets.UTF_8));
			StringBuilder b = new StringBuilder();
			for (int i = 0; i < 8; i++) {
				b.append(String.format("%02x", d[i]));
			}
			return b.toString();
		} catch (Exception e) {
			return "";
		}
	}

	static String env(String name, String fallback) {
		String v = System.getenv(name);
		return v == null || v.isEmpty() ? fallback : v;
	}

	/**
	 * The Heuristics Miner prints its patterns after mining, sorted by a loop that is cubic in their
	 * number: minutes on a log whose net takes seconds. Nobody reads that output, so it is emptied.
	 * Must run before ProM loads the class.
	 */
	private static void silenceHeuristicsMiner() {
		try {
			javassist.CtClass net = javassist.ClassPool.getDefault()
					.get("org.processmining.plugins.heuristicsnet.AnnotatedHeuristicsNet");
			net.getDeclaredMethod("print").setBody("{}");
			net.toClass(Server.class.getClassLoader(), null);
		} catch (Exception e) {
			System.err.println("[mate-prom] the Heuristics Miner keeps its slow debug output: " + e);
		}
	}

	public static void main(String[] args) throws Throwable {
		silenceHeuristicsMiner();
		try {
			Boot.boot(Server.class, MateContexts.Plugin.class, args);
		} catch (java.lang.reflect.InvocationTargetException e) {
			throw e.getCause();
		}
	}
}
