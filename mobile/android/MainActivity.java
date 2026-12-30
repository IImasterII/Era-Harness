package local.era.companion;

import android.annotation.SuppressLint;
import android.Manifest;
import android.app.Activity;
import android.app.AlertDialog;
import android.app.KeyguardManager;
import android.app.NotificationManager;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.pm.PackageManager;
import android.graphics.Bitmap;
import android.net.Uri;
import android.net.http.SslError;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.PowerManager;
import android.text.InputType;
import android.view.Gravity;
import android.view.View;
import android.view.WindowManager;
import android.webkit.CookieManager;
import android.webkit.PermissionRequest;
import android.webkit.SslErrorHandler;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.TextView;
import android.widget.Toast;
import java.io.File;
import java.io.OutputStream;
import org.json.JSONObject;

/** Platform WebView and the system document picker, with no JavaScript-to-Java bridge. */
public final class MainActivity extends Activity {
    private static final int OPEN = 10, SAVE = 11;
    private static final int RECORD = 12, EXPORT = 13, TALK = 14, BACKGROUND = 15;
    private static final int NIGHT = 0xff111417;
    private static final String PREFS = "computer";
    private volatile String address;
    private String origin, wifiAddress;
    private volatile boolean useTail;
    private Documents.Download pendingDownload;
    private Gallery gallery;
    private boolean transferring, pickingDestination, backPending;
    private int chooserLimit, backSequence;
    private Runnable unregisterBack;
    private FrameLayout root;
    private volatile WebView page;
    private ValueCallback<Uri[]> chooser;
    private boolean ready;
    private int attempt;
    private AudioStore audio;
    private final Handler events = new Handler(Looper.getMainLooper());
    private boolean resumed;
    private String pendingMode, pendingExport, lastAudio;
    private LinearLayout offlineControls;

    static boolean allowedOrigin(String origin) { return Transport.allowed(origin); }
    static boolean hasTailRoute(Context context) { return Transport.hasTailRoute(context); }
    static boolean transportAvailable(Context context, String origin) {
        return allowedOrigin(origin) && (!Transport.origin(Home.TAIL).equals(origin) || hasTailRoute(context));
    }

    private boolean local(Uri uri) {
        return uri != null && "https".equals(uri.getScheme()) && uri.getUserInfo() == null
            && address != null && address.equals(uri.getHost()) && uri.getPort() == Home.PORT;
    }

    @Override
    protected void onCreate(Bundle bundle) {
        super.onCreate(bundle);
        gallery = new Gallery(getApplicationContext());
        // Allow the owner's screenshots. Keep conversation previews out of Recents.
        if (Build.VERSION.SDK_INT >= 33) setRecentsScreenshotEnabled(false);
        root = new FrameLayout(this);
        root.setBackgroundColor(NIGHT);
        setContentView(root);
        if (Build.VERSION.SDK_INT >= 33) unregisterBack = BackApi33.listen(this);
        if (Build.VERSION.SDK_INT >= 35) {
            root.setOnApplyWindowInsetsListener((v, insets) -> {
                android.graphics.Insets bars = insets.getInsets(android.view.WindowInsets.Type.systemBars()
                    | android.view.WindowInsets.Type.displayCutout() | android.view.WindowInsets.Type.ime());
                v.setPadding(bars.left, bars.top, bars.right, bars.bottom);
                return insets;
            });
        }
        wifiAddress = getSharedPreferences(PREFS, 0).getString("ip", Home.IP);
        if (!Transport.home(wifiAddress)) wifiAddress = Home.IP;
        String mode = getSharedPreferences(PREFS, 0).getString("transport", Transport.WIFI ? "wifi" : "tailscale");
        audio = AudioStore.get(this);
        if (bundle != null) pendingExport = bundle.getString("export");
        connect("tailscale".equals(mode), wifiAddress);
    }

    @SuppressLint("SetJavaScriptEnabled")
    private void openPage() {
        try {
            page = new WebView(this);
        } catch (RuntimeException err) {
            offline("Не удалось открыть системный WebView. Обнови его в настройках телефона.");
            return;
        }
        page.setBackgroundColor(NIGHT);
        WebSettings settings = page.getSettings();
        settings.setUserAgentString(settings.getUserAgentString() + " EraAndroid/10"
            + (Gallery.supported() ? " EraGallery/1" : ""));
        settings.setMediaPlaybackRequiresUserGesture(false);
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setAllowFileAccess(false);
        settings.setAllowContentAccess(false);
        settings.setGeolocationEnabled(false);
        settings.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        settings.setCacheMode(WebSettings.LOAD_NO_CACHE);
        settings.setSupportMultipleWindows(false);
        settings.setJavaScriptCanOpenWindowsAutomatically(false);
        CookieManager.getInstance().setAcceptThirdPartyCookies(page, false);
        page.setWebViewClient(new WebViewClient() {
            @Override public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest req) {
                Uri uri = req.getUrl();
                if (view != page || !req.isForMainFrame() || !local(uri)) return true;
                if (uri.getPath() != null && uri.getPath().startsWith("/native/")) {
                    if (trustedPage() && !req.isRedirect() && uri.getQuery() == null &&
                            uri.getFragment() == null && "GET".equals(req.getMethod())) {
                        String path = uri.getPath();
                        if ("/native/talk/end".equals(path)) endTalk(null);
                        else if ("/native/background/end".equals(path)) backgroundControl("end");
                        else if (!resumed) return true;
                        else if ("/native/status".equals(path)) publish(true);
                        else if ("/native/background/status".equals(path)) publishBackground(true);
                        else if (path.matches("/native/gallery/auto/[a-f0-9]{32}"))
                            saveImage("/api/deliveries/" + uri.getLastPathSegment(), true);
                        else if (req.hasGesture() && hasWindowFocus()) action(path);
                        else if (path.startsWith("/native/background/start") || path.startsWith("/native/foreground/start"))
                            backgroundError("Нажми кнопку разговора ещё раз.");
                        else if ("/native/talk".equals(uri.getPath()) && talk == Talk.IDLE)
                            talkEvent("error", "Чтобы начать разговор, нажми кнопку ещё раз.");
                        else toast("Нажми кнопку записи ещё раз.");
                    }
                    return true;
                }
                if (Documents.downloadable(uri)) {
                    if (req.hasGesture() && !req.isRedirect() && "GET".equals(req.getMethod())) saveAs(uri);
                    else toast("Нажми ссылку сохранения ещё раз.");
                    return true;
                }
                return !"/".equals(uri.getPath());
            }
            @Override public WebResourceResponse shouldInterceptRequest(WebView view, WebResourceRequest req) {
                if (view == page && local(req.getUrl()) && (!useTail || hasTailRoute(MainActivity.this))) return null;
                return new WebResourceResponse("text/plain", "UTF-8", null);
            }
            @Override public void onPageStarted(WebView view, String url, Bitmap icon) {
                if (view != page) return;
                stopForegroundCall();
                cancelBackgroundRequest();
                endTalk(null);
                cancelBack();
                finishPicking(null);
                ready = false;
            }
            @Override public void doUpdateVisitedHistory(WebView view, String url, boolean reloading) {
                if (view != page) return;
                if (foregroundPage != null && (reloading || !foregroundPage.equals(url))) stopForegroundCall();
                if (backgroundPage != null && (reloading || !backgroundPage.equals(url))) cancelBackgroundRequest();
                if (talk != Talk.IDLE && (reloading || !talkPage.equals(url))) endTalk(null);
            }
            @Override public void onReceivedSslError(WebView view, SslErrorHandler handler, SslError error) {
                handler.cancel();
                if (view != page) return;
                offline("Этот компьютер не прошёл проверку сертификата. Сверь адрес и дату телефона.");
            }
            @Override public void onReceivedError(WebView view, WebResourceRequest req, WebResourceError error) {
                if (view == page && req.isForMainFrame() && local(req.getUrl())) offline(connectionError());
            }
            @Override public void onReceivedHttpError(WebView view, WebResourceRequest req, WebResourceResponse error) {
                if (view == page && req.isForMainFrame()) offline(connectionError());
            }
            @Override public void onPageFinished(WebView view, String url) {
                if (view == page && view.getParent() == root && local(Uri.parse(url)) && "/".equals(Uri.parse(url).getPath())) {
                    if (useTail && !hasTailRoute(MainActivity.this)) { offline(connectionError()); return; }
                    ready = true;
                    if (!useTail) getSharedPreferences(PREFS, 0).edit().putString("ip", address).apply();
                    view.clearHistory();
                    publish(true);
                    galleryEvent("", "ready");
                }
            }
        });
        page.setWebChromeClient(new WebChromeClient() {
            @Override public void onPermissionRequest(PermissionRequest request) {
                grantTalk(request);
            }
            @Override public boolean onShowFileChooser(WebView v, ValueCallback<Uri[]> cb, FileChooserParams p) {
                if (v != page || !trustedPage() || !resumed || chooser != null) return false;
                boolean sound = false;
                for (String type : p.getAcceptTypes()) {
                    if (type.startsWith("audio/") || type.contains(".m4a")) sound = true;
                }
                boolean multiple = !sound && p.getMode() == FileChooserParams.MODE_OPEN_MULTIPLE;
                chooserLimit = multiple ? Documents.MAX_ATTACHMENTS : 1;
                chooser = cb;
                try { startActivityForResult(Documents.picker(sound, multiple), OPEN); }
                catch (RuntimeException err) {
                    finishPicking(null);
                    toast("Не удалось открыть выбор файла.");
                }
                return true;
            }
        });
        page.setDownloadListener((url, agent, disp, mime, size) -> saveAs(Uri.parse(url)));
        int serial = attempt;
        root.addView(page, -1, -1);
        page.loadUrl(origin + "/");
        page.postDelayed(() -> {
            if (!ready && serial == attempt && !isDestroyed())
                offline(connectionError());
        }, 11000);
    }

    private String connectionError() {
        return useTail ? "Нет связи с Эрой. Включи Tailscale на обоих устройствах, проверь, что Эра входит в VPN, и открой «Эра · Телефон» на ПК."
            : "Подключись к домашнему Wi-Fi. Открой «Эра · Телефон» на ПК и сверь адрес.";
    }

    private void dropPage() {
        stopForegroundCall();
        endTalk(null);
        cancelBackgroundRequest();
        cancelBack();
        finishPicking(null);
        ++attempt;
        ready = false;
        offlineControls = null;
        WebView old = page;
        page = null;
        root.removeAllViews();
        if (old != null) {
            old.stopLoading();
            old.onPause();
            root.post(old::destroy);
        }
    }

    private void switchNetwork(boolean tail, String wifi) {
        if ((tail && !Transport.TAIL) || (!tail && !Transport.WIFI)) {
            toast("В этой сборке нет выбранного подключения. Обнови Эру с ПК."); return;
        }
        if (!tail && !Transport.home(wifi)) { toast("Введи адрес домашнего Wi-Fi из окна на ПК."); return; }
        if (ConversationService.active() || backgroundPage != null || talk != Talk.IDLE ||
            !micAvailable() || transferring || pendingDownload != null || chooser != null) {
            toast("Сначала заверши разговор, запись или передачу файла."); return;
        }
        getSharedPreferences(PREFS, 0).edit().putString("transport", tail ? "tailscale" : "wifi").apply();
        connect(tail, wifi);
    }

    private void connect(boolean tail, String wifi) {
        if (isDestroyed()) return;
        dropPage();
        useTail = tail;
        if (!tail) wifiAddress = wifi;
        address = tail ? Home.TAIL : wifiAddress;
        origin = Transport.origin(address);
        if (!allowedOrigin(origin)) {
            offline("Для выбранной сети нет адреса ПК в этой сборке. Выбери другую сеть или обнови приложение.");
            return;
        }
        if (!Transport.select(this, tail)) { offline(connectionError()); return; }
        openPage();
    }

    private void offline(String why) {
        if (isDestroyed()) return;
        dropPage();
        LinearLayout body = new LinearLayout(this);
        body.setOrientation(LinearLayout.VERTICAL);
        body.setGravity(Gravity.CENTER_VERTICAL);
        int pad = (int)(32 * getResources().getDisplayMetrics().density);
        body.setPadding(pad, pad / 2, pad, pad / 2);
        text(body, "Эра", 36, 0xffeeefec);
        text(body, why, 17, 0xffb8bec2);
        if (Transport.TAIL) {
            Button tail = new Button(this);
            tail.setText(useTail ? "Повторить через Tailscale" : "Подключиться через Tailscale");
            tail.setAllCaps(false);
            tail.setOnClickListener(v -> switchNetwork(true, wifiAddress));
            body.addView(tail, -1, -2);
        }
        if (Transport.WIFI) {
            text(body, "Адрес ПК в домашней сети Wi-Fi", 14, 0xfff6bd8b);
            EditText input = new EditText(this);
            input.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI
                | InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS);
            input.setText(wifiAddress);
            input.setSingleLine();
            input.setSelectAllOnFocus(true);
            body.addView(input, -1, -2);
            Button button = new Button(this);
            button.setText(useTail ? "Подключиться по Wi-Fi" : "Повторить по Wi-Fi");
            button.setAllCaps(false);
            button.setOnClickListener(v -> switchNetwork(false, input.getText().toString().trim()));
            body.addView(button, -1, -2);
        }
        offlineControls = new LinearLayout(this);
        offlineControls.setOrientation(LinearLayout.VERTICAL);
        body.addView(offlineControls, -1, -2);
        android.widget.ScrollView scroll = new android.widget.ScrollView(this);
        scroll.setFillViewport(true);
        scroll.addView(body, -1, -2);
        root.addView(scroll, -1, -1);
        publish(true);
    }

    private void text(LinearLayout box, String value, int size, int color) {
        TextView msg = new TextView(this);
        msg.setText(value);
        msg.setTextColor(color);
        msg.setTextSize(size);
        msg.setPadding(0, 0, 0, 36);
        box.addView(msg, -1, -2);
    }

    private void galleryEvent(String id, String status) {
        if (!trustedPage() || isDestroyed()) return;
        String js = "window.dispatchEvent(new CustomEvent('era-gallery',{detail:{since:" +
            gallery.since() + ",id:" + JSONObject.quote(id) + ",status:" + JSONObject.quote(status) + "}}))";
        page.evaluateJavascript(js, null);
    }

    private void saveImage(String path, boolean automatic) {
        if (!Gallery.supported() || !trustedPage() || !resumed || !path.matches(
                "/api/(?:deliveries/[0-9a-f]{32,64}|inputs/[0-9a-f]{32}|photos/[a-zA-Z0-9_-]+/original|" +
                "files/job_[a-zA-Z0-9_-]+/[0-9a-f]{24})")) return;
        Uri target = Uri.parse(origin + path);
        if (!local(target) || !Documents.downloadable(target)) return;
        String id = path.matches("/api/deliveries/[0-9a-f]{32}") ? target.getLastPathSegment() : "";
        long optIn = automatic ? gallery.since() : 0;
        if (automatic && (id.isEmpty() || optIn == 0)) return;
        if (automatic && gallery.saved(id)) { galleryEvent(id, "saved"); return; }
        if (transferring || pendingDownload != null) {
            if (!automatic) toast("Дождись сохранения предыдущего файла.");
            galleryEvent(id, "busy");
            return;
        }
        String cookie = CookieManager.getInstance().getCookie(origin + "/");
        if (cookie == null || cookie.isEmpty() || (useTail && !hasTailRoute(this))) {
            if (!automatic) toast("Проверь соединение с Эрой.");
            galleryEvent(id, "failed");
            return;
        }
        int serial = attempt;
        transferring = true;
        if (!automatic) toast("Сохраняю оригинал в галерею…");
        new Thread(() -> {
            try {
                Documents.Download file = Documents.Download.fetch(getCacheDir(), target.toString(), cookie,
                    null, optIn);
                runOnUiThread(() -> {
                    if (isDestroyed() || serial != attempt || !trustedPage() ||
                            !cookie.equals(CookieManager.getInstance().getCookie(origin + "/")) ||
                            (automatic && gallery.since() != optIn)) {
                        file.close();
                        transferring = false;
                        return;
                    }
                    new Thread(() -> {
                        boolean complete = false;
                        try (Documents.Download received = file) {
                            gallery.publish(getContentResolver(), received, id, optIn);
                            complete = true;
                        } catch (Exception ignored) {}
                        boolean saved = complete;
                        runOnUiThread(() -> {
                            transferring = false;
                            if (isDestroyed() || serial != attempt) return;
                            galleryEvent(id, saved ? "saved" : "failed");
                            if (saved && !automatic) toast("В галерее, альбом «Эра».");
                            if (!saved && !automatic)
                                toast("Не удалось сохранить в галерею. Открой картинку и выбери папку.");
                        });
                    }, "era-gallery-write").start();
                });
            } catch (Exception ex) {
                runOnUiThread(() -> {
                    transferring = false;
                    if (isDestroyed() || serial != attempt) return;
                    galleryEvent(id, "failed");
                    if (!automatic) toast("Не удалось получить фото. Проверь связь и место на телефоне.");
                });
            }
        }, "era-gallery-fetch").start();
    }

    private void saveAs(Uri uri) {
        if (!resumed || !trustedPage() || !local(uri) || !Documents.downloadable(uri)) return;
        if (useTail && !hasTailRoute(this)) { offline(connectionError()); return; }
        if (pendingDownload != null || transferring) {
            toast("Дождись сохранения предыдущего файла.");
            return;
        }
        String cookie = CookieManager.getInstance().getCookie(origin + "/");
        if (cookie == null || cookie.isEmpty()) { toast("Подключи телефон заново."); return; }
        String url = origin + uri.getEncodedPath();
        String label = uri.getFragment();
        File cache = getCacheDir();
        int serial = attempt;
        transferring = true;
        toast("Получаю файл с компьютера…");
        new Thread(() -> {
            try {
                Documents.Download received = Documents.Download.fetch(cache, url, cookie, label);
                runOnUiThread(() -> {
                    transferring = false;
                    if (isDestroyed() || serial != attempt || !trustedPage() ||
                            !cookie.equals(CookieManager.getInstance().getCookie(origin + "/"))) {
                        received.close();
                        return;
                    }
                    pendingDownload = received;
                    chooseDestination();
                });
            } catch (Exception ex) {
                runOnUiThread(() -> {
                    transferring = false;
                    if (!isDestroyed()) toast(ex instanceof SecurityException ? "Подключи телефон заново." :
                        "Не удалось получить файл целиком. Проверь соединение и свободное место.");
                });
            }
        }, "era-receive").start();
    }

    private void chooseDestination() {
        if (pendingDownload == null || pickingDestination || !resumed) return;
        Intent save = new Intent(Intent.ACTION_CREATE_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE);
        save.setType(pendingDownload.type).putExtra(Intent.EXTRA_TITLE, pendingDownload.name);
        pickingDestination = true;
        try { startActivityForResult(save, SAVE); }
        catch (RuntimeException err) {
            saveResult(null);
            toast("Не удалось открыть выбор папки.");
        }
    }

    private void saveResult(Uri location) {
        pickingDestination = false;
        Documents.Download file = pendingDownload;
        pendingDownload = null;
        if (file == null) {
            if (location != null) toast("Сохранение прервано. Выбери файл заново.");
            return;
        }
        if (location == null) { file.close(); return; }
        transferring = true;
        new Thread(() -> {
            boolean complete = false;
            try (Documents.Download owned = file;
                 OutputStream out = getContentResolver().openOutputStream(location, "wt")) {
                owned.save(out);
                complete = true;
            } catch (Exception ex) { complete = false; }
            boolean saved = complete;
            runOnUiThread(() -> {
                transferring = false;
                toast(saved ? "Файл сохранён" : "Запись файла прервалась. Проверь место и повтори сохранение.");
            });
        }, "era-save").start();
    }

    private void finishPicking(Uri[] files) {
        ValueCallback<Uri[]> callback = chooser;
        chooser = null;
        if (callback != null) callback.onReceiveValue(files);
    }

    private void selected(Intent data) {
        Uri[] result = null;
        if (data != null && trustedPage()) {
            try {
                Uri[] files = Documents.selection(data, chooserLimit);
                if (files != null) for (Uri file : files) {
                    if (checkUriPermission(file, android.os.Process.myPid(), android.os.Process.myUid(),
                            Intent.FLAG_GRANT_READ_URI_PERMISSION) != PackageManager.PERMISSION_GRANTED)
                        throw new SecurityException();
                }
                result = files;
            } catch (IllegalArgumentException tooMany) {
                toast(chooserLimit == 1 ? "Выбери один файл." : "Можно прикрепить до шести файлов за раз.");
            } catch (RuntimeException denied) {
                toast("Нет доступа к выбранному файлу. Выбери его через системное меню.");
            }
        }
        finishPicking(result);
    }

    @Override protected void onActivityResult(int request, int result, Intent data) {
        super.onActivityResult(request, result, data);
        if (request == OPEN && chooser != null) {
            selected(result == RESULT_OK ? data : null);
            return;
        }
        Uri uri = result == RESULT_OK && data != null ? data.getData() : null;
        if (uri != null && !Documents.document(uri)) { toast("Выбери доступную папку."); uri = null; }
        if (request == EXPORT && pendingExport != null) {
            if (uri != null) audio.export(uri, pendingExport);
            pendingExport = null;
            publish(true);
        } else if (request == SAVE) saveResult(uri);
    }

    private void toast(String value) { Toast.makeText(this, value, Toast.LENGTH_LONG).show(); }

    private boolean trustedPage() {
        if (!ready || page == null || page.getParent() != root || page.getUrl() == null) return false;
        Uri here = Uri.parse(page.getUrl());
        return local(here) && "/".equals(here.getPath()) && here.getQuery() == null;
    }

    // A user gesture arms exactly one microphone request from the current document.
    // The Android permission dialog may pause this activity before it returns a result.
    private enum Talk { IDLE, REQUESTING, WAITING, READY, CAPTURING }
    private Talk talk = Talk.IDLE;
    private String talkPage;
    private final Runnable talkTimeout = () -> {
        if (talk == Talk.READY) endTalk("Микрофон не открылся. Начни разговор заново.");
    };

    private boolean micGranted() {
        return checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED;
    }

    private boolean micAvailable() {
        return pendingMode == null && backgroundPage == null && !ConversationService.active()
            && (audio.free() || audio.saved());
    }

    // Permission prompts pause the activity. Keep this request only in memory and
    // only for this exact page and cookie. Never restart a call from saved state.
    private String backgroundPage, backgroundCookie, backgroundTarget, lastBackground;
    private String backgroundIssue;
    private boolean backgroundPrompt, offlineCall, allowLocked;
    private String foregroundPage;
    private ScreenMonitor screenMonitor;

    // A shade, a volume popup or a permission dialog can temporarily take focus.
    // Stop only when obscured by the keyguard, screen off, leaving the page or onPause.
    private final class ScreenMonitor extends BroadcastReceiver {
        @Override public void onReceive(Context context, Intent intent) {
            if (!Intent.ACTION_SCREEN_OFF.equals(intent.getAction())) return;
            stopForegroundCall();
            if (backgroundPage != null && !allowLocked)
                backgroundError("Экран был выключен. Начни разговор заново.");
        }
    }

    private boolean screenOpen() {
        return getSystemService(PowerManager.class).isInteractive()
            && !getSystemService(KeyguardManager.class).isKeyguardLocked();
    }

    private void watchScreen() {
        if (screenMonitor != null) return;
        ScreenMonitor monitor = new ScreenMonitor();
        IntentFilter filter = new IntentFilter(Intent.ACTION_SCREEN_OFF);
        if (Build.VERSION.SDK_INT >= 33) registerReceiver(monitor, filter, Context.RECEIVER_NOT_EXPORTED);
        else registerReceiver(monitor, filter);
        screenMonitor = monitor;
    }

    private void stopForegroundCall() {
        if (foregroundPage == null) return;
        foregroundPage = null;
        if (ConversationService.foregroundOnly()) ConversationService.stop(this);
        getWindow().clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        unwatchScreen();
    }

    private void unwatchScreen() {
        if (screenMonitor != null) {
            unregisterReceiver(screenMonitor);
            screenMonitor = null;
        }
    }

    private void cancelBackgroundRequest() {
        if (foregroundPage == null) unwatchScreen();
        backgroundPage = backgroundCookie = backgroundTarget = null;
        backgroundPrompt = allowLocked = false;
    }

    private boolean recorderPermissions() {
        return micGranted() && (Build.VERSION.SDK_INT < 33 ||
            checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) == PackageManager.PERMISSION_GRANTED);
    }

    private void askForRecorder(int request) {
        String[] permissions = Build.VERSION.SDK_INT >= 33
            ? new String[]{Manifest.permission.RECORD_AUDIO, Manifest.permission.POST_NOTIFICATIONS}
            : new String[]{Manifest.permission.RECORD_AUDIO};
        requestPermissions(permissions, request);
    }

    private void backgroundError(String message) {
        cancelBackgroundRequest();
        backgroundIssue = message;
        publishBackground(true);
    }

    private void beginBackground(String target, boolean background) {
        if (!trustedPage() || !resumed || !hasWindowFocus() || backgroundPage != null) return;
        if (ConversationService.active()) { publishBackground(true); return; }
        if (!target.isEmpty() && !target.matches("[a-f0-9]{32}")) {
            backgroundError("Проверь профиль модели на ПК."); return;
        }
        if (!micAvailable() || talk != Talk.IDLE) {
            backgroundError("Сначала заверши текущую запись или разговор."); return;
        }
        if (!transportAvailable(this, origin)) { offline(connectionError()); return; }
        String cookie = CookieManager.getInstance().getCookie(origin + "/");
        if (ConversationState.token(cookie) == null) {
            backgroundError("Подключи телефон к Эре на ПК."); return;
        }
        backgroundIssue = null;
        allowLocked = background;
        backgroundPage = page.getUrl();
        backgroundCookie = cookie;
        backgroundTarget = target;
        if (recorderPermissions()) resumeBackgroundRequest();
        else {
            backgroundPrompt = true;
            try {
                if (!background) watchScreen();
                askForRecorder(BACKGROUND);
            }
            catch (RuntimeException err) { backgroundError("Не удалось запросить разрешения Android."); }
        }
    }

    private void resumeBackgroundRequest() {
        if (backgroundPage == null || backgroundPrompt || !resumed || !hasWindowFocus()) return;
        String target = backgroundTarget, cookie = backgroundCookie, url = backgroundPage;
        boolean background = allowLocked;
        cancelBackgroundRequest();
        if (!trustedPage() || !url.equals(page.getUrl()) || !transportAvailable(this, origin) ||
                !cookie.equals(CookieManager.getInstance().getCookie(origin + "/"))) {
            backgroundError("Соединение изменилось. Начни разговор заново."); return;
        }
        if (!recorderPermissions() || !getSystemService(NotificationManager.class).areNotificationsEnabled()) {
            backgroundError("Для разговора разреши Эре микрофон и уведомления с кнопкой отбоя.");
            return;
        }
        try {
            if (!micAvailable() || talk != Talk.IDLE || !screenOpen()) {
                backgroundError("Открой Эру на экране и повтори вызов."); return;
            }
            if (!background) {
                foregroundPage = url;
                watchScreen();
                getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
            }
            if (!ConversationService.start(this, origin, cookie, target, !target.isEmpty(), background)) {
                stopForegroundCall();
                backgroundError("Не удалось начать разговор. Проверь подключение и доступ к микрофону."); return;
            }
        } catch (RuntimeException denied) {
            stopForegroundCall();
            backgroundError("Открой Эру на экране и повтори вызов."); return;
        }
        publishBackground(true);
    }

    private void backgroundControl(String operation) {
        if ("end".equals(operation)) {
            cancelBackgroundRequest();
            backgroundIssue = null;
            stopForegroundCall();
            if (ConversationService.active() && (offlineControls != null || ConversationService.matches(origin)))
                ConversationService.stop(this);
        } else if (ConversationService.active() && trustedPage() &&
                ConversationService.matchesSession(origin, CookieManager.getInstance().getCookie(origin + "/"))) {
            switch (operation) {
                case "stop": ConversationService.interrupt(this); break;
                case "mute": ConversationService.mute(this, true); break;
                case "resume": ConversationService.mute(this, false); break;
                default: return;
            }
        }
        publishBackground(true);
    }

    private void publishBackground(boolean force) {
        if (!resumed || !trustedPage() || backgroundPage != null) return;
        try {
            if (foregroundPage != null && (!ConversationService.foregroundOnly() || !screenOpen()))
                stopForegroundCall();
            boolean active = ConversationService.active();
            JSONObject data = new JSONObject().put("active", false).put("state", "idle");
            if (backgroundIssue != null && !active) {
                data.put("state", "error").put("message", backgroundIssue);
            } else if (ConversationService.matches(origin)) {
                String cookie = CookieManager.getInstance().getCookie(origin + "/");
                if (ConversationService.matchesSession(origin, cookie)) {
                    data = new JSONObject(ConversationService.snapshot());
                    if (!active) {
                        data.remove("user");
                        data.remove("reply");
                    }
                } else if (active) {
                    if (foregroundPage != null) stopForegroundCall();
                    else ConversationService.stop(this);
                }
            }
            data.put("network", useTail ? "tailscale" : "wifi")
                .put("tailscale", Transport.TAIL).put("wifi", Transport.WIFI);
            String json = data.toString();
            if (!force && json.equals(lastBackground)) return;
            lastBackground = json;
            page.evaluateJavascript("window.dispatchEvent(new CustomEvent('era-background',{detail:JSON.parse(" +
                JSONObject.quote(json) + ")}));", null);
        } catch (org.json.JSONException invalid) {
            if (ConversationService.active()) ConversationService.stop(this);
        }
    }

    private void talkEvent(String state, String message) {
        if (!trustedPage()) return;
        page.evaluateJavascript("window.dispatchEvent(new CustomEvent('era-talk',{detail:{state:" +
            JSONObject.quote(state) + ",message:" + JSONObject.quote(message == null ? "" : message) +
            "}}));", null);
    }

    private void beginTalk() {
        if (talk != Talk.IDLE || !trustedPage() || !resumed || !hasWindowFocus()) return;
        if (!micAvailable()) {
            talkEvent("error", "Сначала заверши запись или фоновый разговор.");
            return;
        }
        talkPage = page.getUrl();
        if (micGranted()) {
            talk = Talk.WAITING;
            resumeTalk();
        } else {
            talk = Talk.REQUESTING;
            try { requestPermissions(new String[]{Manifest.permission.RECORD_AUDIO}, TALK); }
            catch (RuntimeException err) { endTalk("Не удалось запросить доступ к микрофону."); }
        }
    }

    private void resumeTalk() {
        if (talk != Talk.WAITING || !resumed || !hasWindowFocus()) return;
        if (!trustedPage() || !talkPage.equals(page.getUrl()) || !micGranted() || !micAvailable()) {
            endTalk("Не удалось включить микрофон. Начни разговор заново.");
            return;
        }
        talk = Talk.READY;
        events.postDelayed(talkTimeout, 30000);
        talkEvent("ready", null);
    }

    private void grantTalk(PermissionRequest request) {
        String[] resources = request.getResources();
        String source = String.valueOf(request.getOrigin());
        if (talk != Talk.READY || !resumed || !hasWindowFocus() || !trustedPage() ||
                !talkPage.equals(page.getUrl()) || !micGranted() || !micAvailable() ||
                !(origin.equals(source) || (origin + "/").equals(source)) ||
                resources == null || resources.length != 1 ||
                !PermissionRequest.RESOURCE_AUDIO_CAPTURE.equals(resources[0])) {
            request.deny();
            return;
        }
        events.removeCallbacks(talkTimeout);
        talk = Talk.CAPTURING;
        try {
            request.grant(new String[]{PermissionRequest.RESOURCE_AUDIO_CAPTURE});
            getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        } catch (RuntimeException cancelled) {
            endTalk("Не удалось включить микрофон.");
        }
    }

    private void endTalk(String problem) {
        if (talk == Talk.IDLE) return;
        talk = Talk.IDLE;
        talkPage = null;
        events.removeCallbacks(talkTimeout);
        getWindow().clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        // PermissionRequest has no revoke(). The page stops every media track on this
        // event, including tracks from a getUserMedia promise that resolves later.
        talkEvent(problem == null ? "closed" : "error", problem);
    }

    private void action(String path) {
        if (!resumed) return;
        if (path.startsWith("/native/gallery/save/api/")) {
            saveImage(path.substring("/native/gallery/save".length()), false);
            return;
        }
        if ("/native/gallery/on".equals(path) || "/native/gallery/off".equals(path)) {
            if (Gallery.supported()) {
                gallery.enable(path.endsWith("/on"));
                galleryEvent("", "setting");
            }
            return;
        }
        if (path.startsWith("/native/background/start/") || path.startsWith("/native/foreground/start/")) {
            String target = path.substring(path.indexOf("/start/") + "/start/".length());
            if (target.isEmpty()) backgroundError("Проверь выбранную модель.");
            else beginBackground(target, path.startsWith("/native/background/"));
            return;
        }
        switch (path) {
            case "/native/network/tailscale":
            case "/native/network/wifi":
                // Leave the WebView navigation callback before replacing the document.
                int serial = attempt;
                events.post(() -> {
                    if (resumed && serial == attempt && trustedPage())
                        switchNetwork(path.endsWith("tailscale"), wifiAddress);
                });
                return;
            case "/native/background/start": beginBackground("", true); return;
            case "/native/foreground/start": beginBackground("", false); return;
            case "/native/background/end":
            case "/native/background/stop":
            case "/native/background/mute":
            case "/native/background/resume":
                backgroundControl(path.substring("/native/background/".length())); return;
            case "/native/talk": beginTalk(); return;
            case "/native/record/lecture":
            case "/native/record/dictate":
                if (talk != Talk.IDLE || backgroundPage != null || ConversationService.active()) {
                    toast("Сначала заверши разговор."); return;
                }
                if (!audio.free() || pendingMode != null) break;
                pendingMode = path.endsWith("lecture") ? "lecture" : "dictate";
                if (recorderPermissions()) granted();
                else askForRecorder(RECORD);
                break;
            case "/native/stop": CaptureService.stop(this); break;
            case "/native/upload":
                if (trustedPage() && audio.saved()) upload();
                break;
            case "/native/discard":
                if (!audio.saved()) break;
                String expected = audio.id;
                new AlertDialog.Builder(this)
                    .setTitle("Удалить запись с телефона?")
                    .setMessage("Восстановить локальную запись будет нельзя. Если она нужна, сначала сохрани копию.")
                    .setNegativeButton("Отмена", null)
                    .setPositiveButton("Удалить", (dialog, which) -> {
                        if (expected.equals(audio.id)) audio.discard();
                        publish(true);
                    }).show();
                break;
            case "/native/export":
                if (!audio.saved() || pendingExport != null) break;
                File current = audio.current();
                pendingExport = audio.id;
                Intent save = new Intent(Intent.ACTION_CREATE_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE);
                save.setType(current.getName().endsWith(".m4a") ? "audio/mp4" : "audio/aac");
                save.putExtra(Intent.EXTRA_TITLE, "Era-" + current.getName());
                try { startActivityForResult(save, EXPORT); }
                catch (RuntimeException issue) { pendingExport = null; toast("Не удалось открыть выбор папки."); }
                break;
            default: return;
        }
        publish(true);
    }

    private boolean waitingForResume;

    @Override public void onRequestPermissionsResult(int request, String[] names, int[] grants) {
        super.onRequestPermissionsResult(request, names, grants);
        if (request == BACKGROUND) {
            if (!backgroundPrompt || backgroundPage == null) return;
            backgroundPrompt = false;
            if (grants.length == 0 || !recorderPermissions()) {
                backgroundError("Разреши Эре микрофон и уведомления с кнопкой отбоя в настройках телефона.");
            } else resumeBackgroundRequest();
            return;
        }
        if (request == TALK) {
            if (talk != Talk.REQUESTING) return;
            if (grants.length != 1 || grants[0] != PackageManager.PERMISSION_GRANTED || !micGranted()) {
                endTalk("Для разговора разреши Эре доступ к микрофону в настройках телефона.");
            } else {
                talk = Talk.WAITING;
                resumeTalk();
            }
            return;
        }
        if (request != RECORD || pendingMode == null) return;
        if (grants.length == 0 || !recorderPermissions()) {
            pendingMode = null;
            audio.error("Для записи разреши Эре микрофон и уведомления с кнопкой остановки.");
            publish(true);
        } else if (resumed) granted();
        else waitingForResume = true;
    }

    private void granted() {
        waitingForResume = false;
        if (pendingMode == null || !resumed) return;
        String request = pendingMode;
        pendingMode = null;
        if (ConversationService.active() || backgroundPage != null || talk != Talk.IDLE) return;
        if (getSystemService(NotificationManager.class).areNotificationsEnabled())
            CaptureService.start(this, request);
        else audio.error("Включи уведомления Эры, чтобы во время записи была видна кнопка остановки.");
    }

    private void upload() {
        if (useTail && !hasTailRoute(this)) { offline(connectionError()); return; }
        audio.upload(origin, CookieManager.getInstance().getCookie(origin + "/"));
    }

    private void publish(boolean force) {
        if (audio == null || !resumed || isDestroyed()) return;
        boolean web = trustedPage();
        if (web) publishBackground(force);
        if (offlineCall != ConversationService.active()) {
            offlineCall = ConversationService.active();
            force = true;
        }
        if (audio.autoSend && audio.saved()) {
            audio.autoSend = false;
            if (web) { upload(); if (!trustedPage()) return; }
        }
        String data = audio.json();
        if (!force && data.equals(lastAudio)) return;
        lastAudio = data;
        if (web) {
            page.evaluateJavascript("window.dispatchEvent(new CustomEvent('era-audio',{detail:JSON.parse(" +
                JSONObject.quote(data) + ")}));", null);
            audio.reported();
        } else if (offlineControls != null) {
            offlineControls.removeAllViews();
            if (offlineCall) {
                text(offlineControls, "Фоновый разговор с Эрой", 16, 0xfff6bd8b);
                offlineButton("Завершить разговор", "/native/background/end");
                return;
            }
            String label;
            if (audio.recording()) label = "Микрофон включён · " + audio.elapsed() / 60 + " мин " + audio.elapsed() % 60 + " с";
            else if (audio.saved()) label = "Запись на телефоне";
            else if (audio.free()) label = "Лекция без подключения к ПК";
            else label = "Подготавливаю запись…";
            text(offlineControls, label, 16, 0xfff6bd8b);
            if (!audio.message.isEmpty()) text(offlineControls, audio.message, 14, 0xffb8bec2);
            if (audio.recording()) offlineButton("Остановить запись", "/native/stop");
            else if (audio.saved()) {
                offlineButton("Сохранить копию", "/native/export");
                offlineButton("Удалить запись", "/native/discard");
            } else if (audio.free()) offlineButton("Записать лекцию", "/native/record/lecture");
        }
    }

    private void offlineButton(String text, String route) {
        Button b = new Button(this);
        b.setText(text);
        b.setAllCaps(false);
        b.setOnClickListener(v -> action(route));
        offlineControls.addView(b, -1, -2);
    }

    private final Runnable tick = new Runnable() {
        @Override public void run() {
            if (!resumed || isDestroyed()) return;
            if (useTail && page != null && !hasTailRoute(MainActivity.this)) offline(connectionError());
            publish(false);
            events.postDelayed(this, ConversationService.active() ? 200 : audio.recording() ? 600 : 400);
        }
    };
    // Keep references to API 33 types outside the activity for older Huawei devices.
    private static final class BackApi33 {
        static Runnable listen(MainActivity activity) {
            android.window.OnBackInvokedDispatcher dispatcher = activity.getOnBackInvokedDispatcher();
            android.window.OnBackInvokedCallback handler = activity::back;
            dispatcher.registerOnBackInvokedCallback(android.window.OnBackInvokedDispatcher.PRIORITY_DEFAULT, handler);
            return () -> dispatcher.unregisterOnBackInvokedCallback(handler);
        }
    }

    private void cancelBack() {
        ++backSequence;
        backPending = false;
    }

    private void back() {
        if (!resumed || backPending || isDestroyed()) return;
        if (!trustedPage()) {
            if (talk != Talk.IDLE) endTalk(null);
            else moveTaskToBack(true);
            return;
        }
        // Dialogs and tabs live in the web app, independently of WebView history.
        // Only an explicit false from this same document means we're at its root.
        int serial = ++backSequence;
        String before = page.getUrl();
        boolean talking = talk != Talk.IDLE;
        backPending = true;
        events.postDelayed(() -> {
            if (serial != backSequence) return;
            cancelBack();
            if (talking) endTalk(null);
            else toast("Страница не ответила. Повтори переход назад.");
        }, 2000);
        String script = "(function(){if(typeof window.eraBack!=='function')return null;"
            + "var layer=document.getElementById('mask'),modal=layer && !layer.hidden;"
            + "var handled=window.eraBack();return modal && handled?'layer':handled;})()";
        page.evaluateJavascript(script, result -> {
            if (serial != backSequence) return;
            cancelBack();
            if (!resumed || isDestroyed() || !trustedPage()) return;
            if ("\"layer\"".equals(result)) return;
            if (talking) { endTalk(null); return; }
            if ("true".equals(result) || !before.equals(page.getUrl())) return;
            if ("false".equals(result)) moveTaskToBack(true);
            else toast("Обнови страницу Эры для навигации назад.");
        });
    }
    @Override public void onBackPressed() { back(); }
    @Override public void onWindowFocusChanged(boolean focused) {
        super.onWindowFocusChanged(focused);
        if (focused) { resumeTalk(); resumeBackgroundRequest(); }
        else if (talk == Talk.READY || talk == Talk.CAPTURING) endTalk(null);
    }
    @Override protected void onPause() {
        // Older Android versions lack a separate Recents snapshot policy.
        if (Build.VERSION.SDK_INT < 33) getWindow().addFlags(WindowManager.LayoutParams.FLAG_SECURE);
        resumed = false;
        stopForegroundCall();
        if (backgroundPage != null && !allowLocked && !backgroundPrompt)
            backgroundError("Эра была свёрнута. Начни разговор заново.");
        cancelBack();
        if (talk == Talk.READY || talk == Talk.CAPTURING) endTalk(null);
        events.removeCallbacksAndMessages(null);
        if (page != null) { CookieManager.getInstance().flush(); page.onPause(); }
        super.onPause();
    }
    @Override protected void onResume() {
        super.onResume();
        if (Build.VERSION.SDK_INT < 33) getWindow().clearFlags(WindowManager.LayoutParams.FLAG_SECURE);
        resumed = true;
        if (page != null) page.onResume();
        if (waitingForResume) granted();
        resumeTalk();
        resumeBackgroundRequest();
        chooseDestination();
        lastAudio = lastBackground = null;
        events.post(tick);
    }
    @Override protected void onSaveInstanceState(Bundle out) {
        if (pendingExport != null) out.putString("export", pendingExport);
        super.onSaveInstanceState(out);
    }
    @Override protected void onDestroy() {
        stopForegroundCall();
        cancelBack();
        cancelBackgroundRequest();
        if (unregisterBack != null) unregisterBack.run();
        endTalk(null);
        finishPicking(null);
        if (pendingDownload != null) pendingDownload.close();
        if (page != null) { root.removeAllViews(); page.destroy(); }
        super.onDestroy();
    }
}
