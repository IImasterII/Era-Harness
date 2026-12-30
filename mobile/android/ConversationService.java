package local.era.companion;

import android.Manifest;
import android.app.KeyguardManager;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.content.pm.ServiceInfo;
import android.media.AudioAttributes;
import android.media.AudioFocusRequest;
import android.media.AudioManager;
import android.os.Build;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;
import android.os.PowerManager;
import android.os.SystemClock;
import java.net.Proxy;
import java.util.Collections;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;
import okhttp3.ConnectionSpec;
import okhttp3.OkHttpClient;
import okhttp3.Response;
import okhttp3.WebSocket;
import okhttp3.WebSocketListener;
import okio.ByteString;
import org.json.JSONException;

/** Explicitly started from the visible, paired Activity. No redelivery or automatic reconnect. */
public final class ConversationService extends Service {
    private static final String CHANNEL = "era.conversation";
    private static final int NOTICE = 305;
    private static final long MAX_MS = 3 * 60 * 60 * 1000L;
    private static final String LINK_ERROR = "Связь с ПК прервалась. Проверь подключение и начни разговор заново.";
    private static final String AUDIO_ERROR = "Звуковая служба телефона остановилась. Начни разговор заново.";
    private static ConversationState latest;
    private static ConversationService owner;

    // Service, Activity and notification callbacks share the application's main looper.
    static boolean active() { return latest != null && latest.active; }
    static boolean foregroundOnly() { return active() && !latest.background; }
    static boolean matches(String origin) { return latest != null && latest.origin.equals(origin); }
    static boolean matchesSession(String origin, String cookie) {
        return latest != null && latest.matches(origin, cookie);
    }
    static String snapshot() {
        return latest == null ? "{\"state\":\"idle\",\"active\":false}" : latest.snapshot();
    }

    static boolean start(Context context, String origin, String cookie, String target, boolean confirmed) {
        return start(context, origin, cookie, target, confirmed, true);
    }

    static boolean start(Context context, String origin, String cookie, String target,
                         boolean confirmed, boolean background) {
        if (active()) return false;
        try {
            if (!MainActivity.transportAvailable(context, origin) || AudioStore.get(context).recording())
                return false;
            latest = new ConversationState(origin, cookie, target, confirmed, background);
            // Neither a cookie nor a network address is ever carried by an intent.
            if (context.startForegroundService(command(context, "start", latest.id)) != null) return true;
        } catch (RuntimeException unavailable) {
            // Android rejects microphone service launches from the background.
        }
        if (active()) latest.finish("Открой Эру и проверь разрешения микрофона и уведомлений.");
        return false;
    }

    static void stop(Context context) {
        if (!active()) return;
        if (owner != null) owner.end("");
        else latest.finish("");
    }

    static void mute(Context context, boolean muted) {
        if (active() && owner != null) owner.setMuted(muted);
    }

    static void interrupt(Context context) {
        if (active() && owner != null) owner.interruptAnswer();
    }

    private static Intent command(Context context, String action, String id) {
        return new Intent(context, ConversationService.class).setAction(action).putExtra("id", id);
    }

    private final Handler main = new Handler(Looper.getMainLooper());
    private ConversationState call;
    private ConversationAudio audio;
    private AudioFocusRequest focus;
    private AudioManager manager;
    private PowerManager.WakeLock wake;
    private OkHttpClient client;
    private WebSocket socket;
    private long began, interruptedAt;
    private int focusEpoch;
    private AudioAttributes attributes;
    private String issue = "";

    @Override public IBinder onBind(Intent intent) { return null; }

    private boolean live() { return owner == this && call != null && call.active && !call.ending; }

    @Override public int onStartCommand(Intent intent, int flags, int startId) {
        if (intent == null || !active() || !latest.id.equals(intent.getStringExtra("id"))) {
            if (!active()) stopSelf(startId);
            return START_NOT_STICKY;
        }
        String action = intent.getAction();
        if ("start".equals(action) && owner == null) {
            owner = this;
            call = latest;
            try { begin(); }
            catch (RuntimeException unavailable) { end("Открой Эру и проверь доступ к микрофону, сети и уведомлениям."); }
        } else if (live()) {
            if ("end".equals(action)) end("");
            if ("mute".equals(action)) setMuted(true);
            if ("resume".equals(action) && !getSystemService(KeyguardManager.class).isDeviceLocked())
                setMuted(false);
        }
        return START_NOT_STICKY;
    }

    private Notification.Action button(String action, int icon, String label) {
        int flags = PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT;
        PendingIntent intent = PendingIntent.getService(this, call.id.hashCode(), command(this, action, call.id), flags);
        Notification.Action.Builder builder = new Notification.Action.Builder(icon, label, intent);
        if ("resume".equals(action) && Build.VERSION.SDK_INT >= 31) builder.setAuthenticationRequired(true);
        return builder.build();
    }

    private Notification notification() {
        PendingIntent view = PendingIntent.getActivity(this, NOTICE,
            new Intent(this, MainActivity.class).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP),
            PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
        Notification.Builder builder = new Notification.Builder(this, CHANNEL)
            .setSmallIcon(android.R.drawable.ic_btn_speak_now)
            .setContentTitle("Эра · Разговор")
            .setContentText(call.muted ? "Микрофон выключен" :
                call.started ? "Микрофон включён" : "Подключение к ПК…")
            .setVisibility(Notification.VISIBILITY_PRIVATE).setCategory(Notification.CATEGORY_SERVICE)
            .setContentIntent(view).setOngoing(true).setOnlyAlertOnce(true)
            .setWhen(System.currentTimeMillis() - (SystemClock.elapsedRealtime() - began)).setUsesChronometer(true)
            .addAction(call.muted ? button("resume", android.R.drawable.ic_btn_speak_now, "Включить микрофон")
                                  : button("mute", android.R.drawable.ic_lock_silent_mode, "Выключить микрофон"))
            .addAction(button("end", android.R.drawable.ic_menu_close_clear_cancel, "Завершить"));
        if (Build.VERSION.SDK_INT >= 31)
            builder.setForegroundServiceBehavior(Notification.FOREGROUND_SERVICE_IMMEDIATE);
        return builder.build();
    }

    private boolean permitted() {
        NotificationManager nm = getSystemService(NotificationManager.class);
        NotificationChannel channel = nm.getNotificationChannel(CHANNEL);
        return channel != null && channel.getImportance() != NotificationManager.IMPORTANCE_NONE
            && nm.areNotificationsEnabled()
            && (Build.VERSION.SDK_INT < 33 || checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS)
                == PackageManager.PERMISSION_GRANTED)
            && checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED;
    }

    private void begin() {
        began = SystemClock.elapsedRealtime();
        NotificationChannel channel = new NotificationChannel(CHANNEL, "Голосовой разговор", NotificationManager.IMPORTANCE_LOW);
        channel.setShowBadge(false);
        channel.setLockscreenVisibility(Notification.VISIBILITY_PRIVATE);
        getSystemService(NotificationManager.class).createNotificationChannel(channel);
        if (!permitted() || AudioStore.get(this).recording() || !MainActivity.transportAvailable(this, call.origin))
            throw new SecurityException();
        if (Build.VERSION.SDK_INT >= 30)
            startForeground(NOTICE, notification(), ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE
                | ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK);
        else startForeground(NOTICE, notification());
        wake = getSystemService(PowerManager.class).newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "Era:Conversation");
        wake.acquire(MAX_MS + 10000);
        // OkHttp's default TLS manager honours the APK's private network_security_config.
        client = new OkHttpClient.Builder()
            .connectionSpecs(Collections.singletonList(ConnectionSpec.MODERN_TLS))
            .proxy(Proxy.NO_PROXY).followRedirects(false).followSslRedirects(false)
            .retryOnConnectionFailure(false).connectTimeout(7, TimeUnit.SECONDS)
            // Large answers and attachments may briefly delay the pong behind audio.
            .writeTimeout(15, TimeUnit.SECONDS).pingInterval(20, TimeUnit.SECONDS).build();
        socket = client.newWebSocket(call.takeRequest(), new SocketEvents());
        main.postDelayed(watch, 1500);
    }

    private final Runnable watch = new Runnable() {
        @Override public void run() {
            if (!live()) return;
            long now = SystemClock.elapsedRealtime();
            try {
                if (!permitted()) end("Доступ к микрофону или уведомлениям отключён.");
                else if (!MainActivity.transportAvailable(ConversationService.this, call.origin)) end(LINK_ERROR);
                else if (now - began >= MAX_MS) end("Прошло три часа. Можно начать новый разговор.");
                else if (!call.started && now - began > ("warming".equals(call.state) ? 120000 : 20000))
                    end("ПК не подготовил голос вовремя. Открой Эру на ПК и попробуй снова.");
                else if (call.interrupting && now - interruptedAt > 8000) end(LINK_ERROR);
                else main.postDelayed(this, 1500);
            } catch (RuntimeException unavailable) { end(LINK_ERROR); }
        }
    };

    private final class SocketEvents extends WebSocketListener {
        private final AtomicInteger queued = new AtomicInteger();

        @Override public void onOpen(WebSocket ws, Response reply) {
            main.post(() -> { if (live() && socket == ws && !ws.send(call.hello())) end(LINK_ERROR); });
        }

        private void disconnected(WebSocket ws) {
            main.post(() -> { if (socket == ws) end(LINK_ERROR); });
        }

        private void receive(WebSocket ws, String text, ByteString pcm) {
            if (queued.incrementAndGet() > 96 || (pcm != null && pcm.size() > 64008)
                    || (text != null && text.length() > 128 * 1024)) {
                ws.cancel();
                disconnected(ws);
                return;
            }
            main.post(() -> {
                queued.decrementAndGet();
                if (!live() || socket != ws) return;
                try {
                    if (text != null) event(text);
                    else if (!call.interrupting && "speaking".equals(call.state)) {
                        if (focus == null) {
                            try { focusForPlayback(); }
                            catch (RuntimeException unavailable) {
                                end("Android не выделил звук для ответа. Заверши другой звонок или воспроизведение.");
                                return;
                            }
                        }
                        audio.enqueue(call.turn, pcm);
                    }
                } catch (JSONException | IllegalArgumentException invalid) {
                    end("Не удалось прочитать ответ от ПК. Проверь версии Эры на обоих устройствах.");
                } catch (RuntimeException failed) {
                    end(audio == null ? "Не удалось запустить микрофон телефона."
                        : "Не удалось принять звук ответа. Попробуй начать разговор снова.");
                }
            });
        }
        @Override public void onMessage(WebSocket ws, String text) { receive(ws, text, null); }
        @Override public void onMessage(WebSocket ws, ByteString pcm) { receive(ws, null, pcm); }
        @Override public void onClosing(WebSocket ws, int code, String reason) { disconnected(ws); }
        @Override public void onFailure(WebSocket ws, Throwable failure, Response reply) {
            if (failure instanceof java.net.SocketTimeoutException) {
                main.post(() -> {
                    if (socket == ws) end("Телефон не дождался ответа по сети. Проверь соединение с ПК.");
                });
            } else disconnected(ws);
        }
    }

    private void event(String text) throws JSONException {
        switch (call.receive(text)) {
            case "error": end(call.message); break;
            case "ready":
                if (audio == null) startAudio();
                break;
            case "hint":
            case "stopped":
                audio.flushOutput();
                releaseFocus();
                break;
            case "finish": audio.enqueue(call.turn, null); break;
            default: break;
        }
    }

    private void startAudio() {
        if (!permitted() || AudioStore.get(this).recording()) throw new SecurityException();
        attributes = new AudioAttributes.Builder().setUsage(AudioAttributes.USAGE_MEDIA)
            .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH).build();
        manager = getSystemService(AudioManager.class);
        ConversationAudio worker = new ConversationAudio(manager, attributes, new AudioEvents());
        if (call.muted) {
            worker.mute(true);
            if (!send("mute")) return;
        }
        worker.start();
        audio = worker;
        getSystemService(NotificationManager.class).notify(NOTICE, notification());
    }

    private void focusForPlayback() {
        // Listening must not pause music. Only request ducking while an answer plays.
        int epoch = ++focusEpoch;
        focus = new AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN_TRANSIENT_MAY_DUCK)
            .setAudioAttributes(attributes)
            .setOnAudioFocusChangeListener(change -> {
                if (epoch == focusEpoch && (change == AudioManager.AUDIOFOCUS_LOSS
                        || change == AudioManager.AUDIOFOCUS_LOSS_TRANSIENT))
                    end("Другая программа заняла звук. Начни разговор заново.");
            }, main).build();
        if (manager.requestAudioFocus(focus) != AudioManager.AUDIOFOCUS_REQUEST_GRANTED)
            throw new IllegalStateException();
    }

    private void releaseFocus() {
        if (focus == null) return;
        focusEpoch++;
        try { manager.abandonAudioFocusRequest(focus); } catch (RuntimeException ignored) {}
        focus = null;
    }

    private final class AudioEvents implements ConversationAudio.Listener {
        @Override public void captured(ByteString frame, float level, int db, int epoch) {
            long captured = SystemClock.elapsedRealtime();
            main.post(() -> {
                if (!live() || call.muted || !call.started || audio.inputEpoch != epoch) return;
                if (SystemClock.elapsedRealtime() - captured > 600) return;
                call.level = level;
                call.micDb = db;
                call.micSource = audio.micSource;
                call.echo = audio.echoEnabled;
                call.micPackets++;
                call.micZeroMs = audio.zeroMs;
                call.micRecoveries = audio.recoveries;
                if (socket.queueSize() > 32000 || !socket.send(frame)) end(LINK_ERROR);
            });
        }
        @Override public void playing(int turn, int epoch) {
            main.post(() -> {
                if (live() && call.reportPlayback && !call.interrupting && call.turn == turn
                        && audio.outputEpoch == epoch && "speaking".equals(call.state)) {
                    call.reportPlayback = false;
                    send("playing");
                }
            });
        }
        @Override public void drained(int turn, int epoch) {
            main.post(() -> {
                if (live() && !call.interrupting && call.turn == turn && audio.outputEpoch == epoch) {
                    releaseFocus();
                    send("drained");
                }
            });
        }
        @Override public void released(String problem) {
            main.post(() -> {
                audio = null;
                if (live()) end(problem.isEmpty() ? AUDIO_ERROR : problem);
                else finishService();
            });
        }
    }

    private boolean send(String action) {
        if (socket.send("{\"action\":\"" + action + "\",\"turn\":" + call.turn + "}")) return true;
        end(LINK_ERROR);
        return false;
    }

    private void setMuted(boolean value) {
        if (!live() || value == call.muted) return;
        call.muted = value;
        call.level = 0;
        call.micDb = -120;
        call.micZeroMs = 0;
        call.echo = false;
        if (value && "hearing".equals(call.state)) call.state = "ready";
        if (audio != null) {
            audio.mute(value);
            if (!send(value ? "mute" : "resume")) return;
        }
        try { getSystemService(NotificationManager.class).notify(NOTICE, notification()); }
        catch (RuntimeException unavailable) { end("Уведомления недоступны."); }
    }

    private void interruptAnswer() {
        if (!live() || !call.started || call.interrupting) return;
        call.interrupting = true;
        call.state = "interrupt";
        interruptedAt = SystemClock.elapsedRealtime();
        audio.flushOutput();
        releaseFocus();
        send("stop");
    }

    private void end(String problem) {
        if (!live()) return;
        call.ending = true;
        issue = problem;
        main.removeCallbacks(watch);
        if (audio != null) audio.shutdown();
        // Hangup closes the transport. Only an explicit interrupt sends a stop command.
        if (socket != null) socket.cancel();
        if (client != null) {
            client.connectionPool().evictAll();
            client.dispatcher().executorService().shutdown();
        }
        if (audio == null) finishService();
    }

    private void finishService() {
        if (owner != this || call == null || !call.ending) return;
        releaseFocus();
        try { if (wake != null && wake.isHeld()) wake.release(); } catch (RuntimeException ignored) {}
        socket = null;
        client = null;
        call.finish(issue);
        owner = null;
        stopForeground(STOP_FOREGROUND_REMOVE);
        stopSelf();
    }

    @Override public void onDestroy() {
        end("");
        super.onDestroy();
    }
}
