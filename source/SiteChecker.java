import com.google.gson.*;
import okhttp3.*;
import java.io.*;
import java.nio.charset.StandardCharsets;
import java.util.*;
import java.util.concurrent.*;

public class SiteChecker {
  static final OkHttpClient CLIENT = new OkHttpClient.Builder()
      .connectTimeout(5, TimeUnit.SECONDS)
      .readTimeout(8, TimeUnit.SECONDS)
      .writeTimeout(8, TimeUnit.SECONDS)
      .followRedirects(true).followSslRedirects(true).build();
  static final Gson GSON = new GsonBuilder().disableHtmlEscaping().create();
  static final ExecutorService SITE_POOL = Executors.newFixedThreadPool(64);
  static final java.util.concurrent.atomic.AtomicInteger SITE_DONE = new java.util.concurrent.atomic.AtomicInteger();

  static String readHead(ResponseBody body, int max) throws IOException {
    if (body == null) return "";
    try (InputStream in = body.byteStream(); ByteArrayOutputStream out = new ByteArrayOutputStream()) {
      byte[] b = new byte[2048]; int n, total = 0;
      while ((n = in.read(b)) > 0 && total < max) {
        int take = Math.min(n, max - total); out.write(b, 0, take); total += take;
      }
      return out.toString(StandardCharsets.UTF_8.name());
    }
  }
  static String absolute(String s) {
    if (s == null) return null;
    s = s.trim().split(";", 2)[0];
    return (s.startsWith("http://") || s.startsWith("https://")) ? s : null;
  }
  static String firstUrl(JsonElement e) {
    if (e == null || e.isJsonNull()) return null;
    if (e.isJsonPrimitive() && e.getAsJsonPrimitive().isString()) return absolute(e.getAsString());
    if (e.isJsonArray()) for (JsonElement x : e.getAsJsonArray()) { String u = firstUrl(x); if (u != null) return u; }
    if (e.isJsonObject()) for (Map.Entry<String,JsonElement> x : e.getAsJsonObject().entrySet()) { String u = firstUrl(x.getValue()); if (u != null) return u; }
    return null;
  }
  static boolean structured(String body, String contentType, boolean binary) {
    if (body == null || body.trim().isEmpty()) return false;
    if (binary) return true;
    String s = body.trim().toLowerCase(Locale.ROOT);
    if (s.startsWith("<!doctype html") || s.startsWith("<html") || s.contains("captcha") || s.contains("访问验证")) return false;
    if (s.startsWith("{") || s.startsWith("[")) {
      return true;
    }
    return s.startsWith("<?xml") || s.startsWith("<rss") || s.startsWith("<list") || s.startsWith("<video") ||
           (contentType != null && (contentType.toLowerCase(Locale.ROOT).contains("xml") || contentType.toLowerCase(Locale.ROOT).contains("json")) && s.startsWith("<"));
  }
  static JsonObject probe(String url, boolean binary) {
    long start = System.nanoTime();
    JsonObject r = new JsonObject(); r.addProperty("url", url);
    try {
      HttpUrl parsed = HttpUrl.parse(url);
      if (parsed == null) throw new IOException("地址格式无效");
      Request request = new Request.Builder().url(parsed).header("User-Agent", "Mozilla/5.0 (compatible; JiangJiangSiteCheck/1.0)")
          .header("Accept", "application/json,application/xml,text/plain,*/*").get().build();
      try (Response response = CLIENT.newCall(request).execute()) {
        String body = readHead(response.body(), 16384);
        String ct = response.header("Content-Type", "");
        boolean ok = response.isSuccessful() && structured(body, ct, binary);
        r.addProperty("available", ok);
        r.addProperty("status_code", response.code());
        r.addProperty("latency_ms", (System.nanoTime()-start)/1_000_000L);
        if (!ok) r.addProperty("error", response.isSuccessful() ? "响应内容不是有效站点数据" : "HTTP " + response.code());
      }
    } catch (Exception ex) {
      r.addProperty("available", false);
      r.addProperty("latency_ms", (System.nanoTime()-start)/1_000_000L);
      r.addProperty("error", ex.getMessage() == null ? ex.getClass().getSimpleName() : ex.getMessage());
    }
    return r;
  }
  static String appendAcList(String url) {
    try {
      HttpUrl u = HttpUrl.parse(url); if (u == null) return url;
      if (u.queryParameter("ac") != null) return url;
      return u.newBuilder().addQueryParameter("ac", "list").build().toString();
    } catch (Exception e) { return url; }
  }
  static JsonObject checkLine(JsonObject target) {
    JsonObject out = new JsonObject();
    String source = target.get("name").getAsString(), url = target.get("url").getAsString();
    out.addProperty("name", source); out.addProperty("url", url);
    if (target.has("line_no")) out.add("line_no", target.get("line_no"));
    boolean checkSites = !target.has("check_sites") || target.get("check_sites").getAsBoolean();
    out.addProperty("site_checked", checkSites);
    JsonArray sitesOut = new JsonArray();
    try {
      JsonObject root;
      JsonObject fetch = probe(url, false);
      if (!fetch.get("available").getAsBoolean()) throw new IOException(fetch.has("error") ? fetch.get("error").getAsString() : "线路配置不可访问");
      if (!checkSites) {
        out.addProperty("available", true);
        out.addProperty("site_total", 0); out.addProperty("site_available", 0); out.addProperty("site_failed", 0);
        out.add("sites", sitesOut);
        out.addProperty("latency_ms", fetch.has("latency_ms") ? fetch.get("latency_ms").getAsLong() : 0);
        out.addProperty("status_code", fetch.has("status_code") ? fetch.get("status_code").getAsInt() : 200);
        return out;
      }
      Request req = new Request.Builder().url(url).header("User-Agent", "Mozilla/5.0 (compatible; JiangJiangSiteCheck/1.0)").get().build();
      try (Response response = CLIENT.newCall(req).execute()) {
        String body = readHead(response.body(), 8 * 1024 * 1024);
        JsonElement parsed = JsonParser.parseString(body);
        if (!parsed.isJsonObject()) throw new IOException("配置不是 JSON 对象");
        root = parsed.getAsJsonObject();
      }
      JsonArray sites = root.getAsJsonArray("sites");
      if (sites == null) throw new IOException("配置中没有 sites 列表");
      String spider = firstUrl(root.get("spider"));
      List<JsonObject> candidates = new ArrayList<>();
      List<Future<JsonObject>> siteFutures = new ArrayList<>();
      for (JsonElement el : sites) {
        if (!el.isJsonObject()) continue;
        JsonObject site = el.getAsJsonObject();
        siteFutures.add(SITE_POOL.submit(() -> {
          String api = site.has("api") && site.get("api").isJsonPrimitive() ? site.get("api").getAsString() : "";
          int type = site.has("type") && site.get("type").isJsonPrimitive() ? site.get("type").getAsInt() : 1;
          String targetUrl = null; boolean binary = false;
          if (type == 0 || type == 1 || type == 4) {
            targetUrl = absolute(api);
            if (targetUrl != null) targetUrl = appendAcList(targetUrl);
          }
          if (targetUrl == null && site.has("ext")) targetUrl = firstUrl(site.get("ext"));
          if (targetUrl == null) targetUrl = absolute(api);
          if (targetUrl == null && type == 3) { targetUrl = firstUrl(site.get("jar")); if (targetUrl == null) targetUrl = spider; binary = true; }
          JsonObject checked = new JsonObject();
          checked.add("site", site);
          if (targetUrl == null) {
            checked.addProperty("available", false); checked.addProperty("error", "该站点没有可独立检测的网络地址");
          } else {
            JsonObject p = probe(targetUrl, binary);
            checked.add("check", p); checked.addProperty("available", p.get("available").getAsBoolean());
          }
          return checked;
        }));
      }
      for (Future<JsonObject> future : siteFutures) {
        JsonObject checked = future.get();
        candidates.add(checked); sitesOut.add(checked);
        int done = SITE_DONE.incrementAndGet();
        if (done % 25 == 0) System.err.println("[站点进度] 已完成 " + done + " 个站点检测");
      }
      long good = candidates.stream().filter(x -> x.get("available").getAsBoolean()).count();
      out.addProperty("available", good > 0);
      out.addProperty("site_total", candidates.size());
      out.addProperty("site_available", good);
      out.addProperty("site_failed", candidates.size()-good);
      out.add("sites", sitesOut);
      out.addProperty("latency_ms", fetch.has("latency_ms") ? fetch.get("latency_ms").getAsLong() : 0);
      out.addProperty("status_code", fetch.has("status_code") ? fetch.get("status_code").getAsInt() : 200);
      if (good == 0) out.addProperty("error", "线路内没有可用站点");
    } catch (Exception ex) {
      out.addProperty("available", false); out.addProperty("site_total", 0);
      out.addProperty("site_available", 0); out.addProperty("site_failed", 0);
      out.add("sites", sitesOut);
      out.addProperty("error", ex.getMessage() == null ? "检测失败" : ex.getMessage());
    }
    return out;
  }
  public static void main(String[] args) throws Exception {
    String input = new String(System.in.readAllBytes(), StandardCharsets.UTF_8);
    JsonArray targets = JsonParser.parseString(input).getAsJsonArray();
    ExecutorService pool = Executors.newFixedThreadPool(20);
    try {
      List<Future<JsonObject>> futures = new ArrayList<>();
      for (JsonElement e : targets) futures.add(pool.submit(() -> checkLine(e.getAsJsonObject())));
      JsonArray result = new JsonArray();
      int completed = 0;
      for (Future<JsonObject> f : futures) {
        JsonObject line = f.get(); result.add(line);
        completed++;
        System.err.println("[线路进度] " + completed + "/" + targets.size() + " " + line.get("name").getAsString() + " · " + line.get("url").getAsString());
      }
      System.out.println(GSON.toJson(result));
    } finally { pool.shutdownNow(); SITE_POOL.shutdownNow(); }
  }
}
