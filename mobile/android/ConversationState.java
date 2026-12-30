package local.era.companion;

import java.util.UUID;
import okhttp3.Request;
import okio.ByteString;
import org.json.JSONException;
import org.json.JSONObject;

/** One foreground call. All mutations occur on the main thread. No persistent session. */
final class ConversationState {
    final String id = UUID.randomUUID().toString().replace("-", "");
    final String origin, target;
    final boolean background;
    private final ByteString session;
    private String token;
    String state = "connecting", message = "", user = "", reply = "", delivery = "";
    boolean active = true, muted, started, interrupting, ending;
    boolean reportPlayback;
    int turn;
    float level;
    String micSource = "";
    boolean echo;
    int micPackets, micZeroMs, micRecoveries, micDb = -120;

    static String token(String cookies) {
        if (cookies == null || cookies.length() > 8192 || cookies.indexOf('\r') >= 0 || cookies.indexOf('\n') >= 0)
            return null;
        String value = null;
        for (String entry : cookies.split(";")) {
            entry = entry.trim();
            if (!entry.startsWith("__Host-era=")) continue;
            if (value != null) return null;
            value = entry.substring("__Host-era=".length());
            if (!value.matches("[A-Za-z0-9_-]{43}")) return null;
        }
        return value;
    }

    ConversationState(String origin, String cookies, String target, boolean confirmed) {
        this(origin, cookies, target, confirmed, true);
    }

    ConversationState(String origin, String cookies, String target, boolean confirmed, boolean background) {
        token = token(cookies);
        if (token == null || !MainActivity.allowedOrigin(origin) || target == null
                || (!target.isEmpty() && (!confirmed || !target.matches("[a-f0-9]{32}"))))
            throw new IllegalArgumentException();
        this.origin = origin;
        this.target = target;
        this.background = background;
        session = ByteString.encodeUtf8(token).sha256();
    }

    boolean matches(String origin, String cookies) {
        String value = token(cookies);
        return this.origin.equals(origin) && value != null && session.equals(ByteString.encodeUtf8(value).sha256());
    }

    Request takeRequest() {
        if (token == null || !active || ending) throw new IllegalStateException();
        Request request = new Request.Builder().url(origin + "/api/talk")
            .header("Origin", origin).header("Cookie", "__Host-era=" + token).build();
        token = null;
        if (!request.isHttps() || !request.url().toString().equals(origin + "/api/talk"))
            throw new IllegalArgumentException();
        return request;
    }

    String hello() {
        // A nonempty target was accepted only with explicit confirmation.
        return "{\"action\":\"start\",\"background\":" + background + ",\"target\":\"" + target
            + "\",\"confirmed\":" + !target.isEmpty() + "}";
    }

    String snapshot() {
        try {
            String status = !muted && "ready".equals(state) && micZeroMs >= 2000
                ? "С микрофона нет звука. Проверь доступ и скажи что-нибудь." : message;
            return new JSONObject().put("state", state).put("id", id).put("target", target)
                .put("background", background).put("micSource", micSource).put("echo", echo)
                .put("micPackets", micPackets).put("micZeroMs", micZeroMs)
                .put("micRecoveries", micRecoveries).put("micDb", micDb)
                .put("active", active).put("muted", muted).put("started", started && active)
                .put("level", (double)level).put("turn", turn).put("message", status)
                .put("user", user).put("reply", reply).put("delivery", delivery).toString();
        } catch (JSONException problem) {
            throw new IllegalStateException();
        }
    }

    /** Return the accepted event, ignoring late packets from an interrupted response. */
    String receive(String raw) throws JSONException {
        if (raw.length() > 128 * 1024) throw new IllegalArgumentException();
        JSONObject obj = new JSONObject(raw);
        String event = obj.getString("event");
        if ("error".equals(event)) {
            message = obj.optString("message", "Разговор прерван.");
            if (message.isEmpty() || message.length() > 500) message = "Разговор прерван.";
            return event;
        }
        int serial = obj.getInt("turn");
        if (serial < turn || (interrupting && !"stopped".equals(event))
                || (muted && "hearing".equals(event))) return "";
        if (!started && !"ready".equals(event) && !"warming".equals(event))
            throw new IllegalArgumentException();
        turn = serial;
        // The PC commonly sends ready immediately after a hint. Keep it until the next phase.
        if (!"ready".equals(event)) message = "";
        switch (event) {
            case "warming":
                if (started) throw new IllegalArgumentException();
                break;
            case "ready":
                started = true;
                break;
            case "hearing":
            case "recognizing":
                break;
            case "speaking":
                reportPlayback = obj.optBoolean("reportPlayback", false);
                break;
            case "thinking":
                user = obj.getString("text");
                reply = delivery = "";
                break;
            case "answer":
                reply = obj.getString("text");
                delivery = obj.optString("delivery", "");
                if (!delivery.matches("[a-f0-9]{32}")) delivery = "";
                break;
            case "hint":
            case "stopped":
                interrupting = false;
                message = obj.optString("message", "Остановлено. Можешь говорить.");
                state = "ready";
                return event;
            case "finish":
                if (!"speaking".equals(state)) throw new IllegalArgumentException();
                return event;
            default:
                throw new IllegalArgumentException();
        }
        state = event;
        return event;
    }

    void finish(String issue) {
        token = null;
        message = issue;
        state = issue.isEmpty() ? "closed" : "error";
        active = started = muted = false;
        level = 0;
        micDb = -120;
        echo = false;
    }
}
