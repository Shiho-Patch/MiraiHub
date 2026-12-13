package io.github.xiaofan6ya.workbuddy2api;

import android.Manifest;
import android.app.Activity;
import android.app.AlertDialog;
import android.content.*;
import android.content.pm.PackageManager;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.net.Uri;
import android.os.*;
import android.view.*;
import android.webkit.*;
import android.widget.*;
import org.json.JSONObject;
import com.chaquo.python.Python;
import java.io.OutputStream;
import java.nio.charset.StandardCharsets;

public class MainActivity extends Activity {
    private static boolean startupTransitionShown;
    private final Handler handler = new Handler(Looper.getMainLooper());
    private WebView web;

    private void applySystemTheme(boolean dark) {
        // 与 Web 登录页同源：星空银 #f3f5f7 / 星空灰 #0c1015。
        int background = dark ? Color.rgb(12, 16, 21) : Color.rgb(243, 245, 247);
        getWindow().getDecorView().setSystemUiVisibility(View.SYSTEM_UI_FLAG_LAYOUT_STABLE |
            View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN | View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION |
            (dark ? 0 : View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR) |
            (!dark && Build.VERSION.SDK_INT >= 26 ? View.SYSTEM_UI_FLAG_LIGHT_NAVIGATION_BAR : 0));
        getWindow().getDecorView().setBackgroundColor(background);
        if (web != null) {
            web.setBackgroundColor(background);
            ((View) web.getParent()).setBackgroundColor(background);
        }
        applyBootTheme(dark);
    }

    /** 系统当前是否处于深色模式（页面主题同步过来之前的启动页判据）。 */
    private boolean isSystemDark() {
        int mask = getResources().getConfiguration().uiMode & android.content.res.Configuration.UI_MODE_NIGHT_MASK;
        return mask == android.content.res.Configuration.UI_MODE_NIGHT_YES;
    }

    /** 启动页卡片配色跟随主题：页面主题（WBMobile.setTheme）与系统深色都走这里。 */
    private void applyBootTheme(boolean dark) {
        if (boot == null) return;
        int background = Color.parseColor(dark ? "#0c1015" : "#f3f5f7");
        int foreground = Color.parseColor(dark ? "#edf2f7" : "#202a34");
        int muted = Color.parseColor(dark ? "#94a3b2" : "#657584");
        int accent = Color.parseColor(dark ? "#c9d3df" : "#4b657b");
        boot.setBackgroundColor(background);
        GradientDrawable surface = new GradientDrawable();
        surface.setColor(Color.parseColor(dark ? "#14191f" : "#ffffff"));
        surface.setCornerRadius(dp(24));
        surface.setStroke(dp(1), Color.parseColor(dark ? "#2a333e" : "#dce3e9"));
        card.setBackground(surface);
        bootMark.setDark(dark); bootOrbit.setDark(dark);
        bootTag.setTextColor(muted); bootBrand.setTextColor(foreground); bootTitle.setTextColor(foreground);
        status.setTextColor(muted); footnote.setTextColor(muted); details.setTextColor(accent);
        progress.setIndeterminateTintList(android.content.res.ColorStateList.valueOf(accent));
        progress.setProgressBackgroundTintList(android.content.res.ColorStateList.valueOf(
            Color.parseColor(dark ? "#2a333e" : "#dce3e9")));
        restart.setTextColor(Color.parseColor(dark ? "#18212c" : "#ffffff"));
        GradientDrawable action = new GradientDrawable();
        action.setColor(accent); action.setCornerRadius(dp(10)); restart.setBackground(action);
    }

    /**
     * 把状态栏高度写进页面的 `--wb-safe-top`（顶栏 sticky top 用）。
     * WebView 里 `env(safe-area-inset-top)` 并不总可用，原生注入最稳。
     *
     * ⚠ **单位必须换算**（2026-12-01 用户反馈）。`WindowInsets` 给的是**物理
     * 像素**，而页面的 CSS px 在这里等于 **dp**（viewport 宽=device-width）。
     * 原来直接把物理像素写进 `--wb-safe-top`，3x 屏上顶栏被顶下去三倍状态栏
     * 的高度 —— 用户看到的就是「上面空了一大片，那明明不是安全区」，
     * 并且打开抽屉遮罩时顶部那条空白不跟着内容一起变暗，像裂成两块。
     * 这里除以 density 换成 CSS px，`--wb-safe-top` 与
     * `env(safe-area-inset-top)` 的语义才一致。
     */
    private void applySafeTop(int top) {
        float density = getResources().getDisplayMetrics().density;
        if (density <= 0f) density = 1f;
        int css = Math.max(0, Math.round(top / density));
        if (css == lastSafeTop) return;
        lastSafeTop = css;
        injectSafeTop();
    }

    /** 重新注入 --wb-safe-top：页面导航会换掉整个 DOM，落页后要补一次。 */
    private void injectSafeTop() {
        if (web == null || lastSafeTop < 0) return;
        web.evaluateJavascript(
            "document.documentElement.dataset.nativeShell='android';document.documentElement.style.setProperty('--wb-safe-top','" + lastSafeTop + "px')", null);
    }
    private TextView status;
    private FrameLayout boot;
    private TextView bootTitle;
    private ProgressBar progress;
    private Button details;
    /** 启动页卡片与其中的文案（applyBootTheme 换肤用）。 */
    private LinearLayout card;
    private BootArtwork bootMark, bootOrbit;
    private TextView bootTag, bootBrand, footnote;
    /** 最近一次注入页面的状态栏高度；-1 表示还没量到。 */
    private int lastSafeTop = -1;
    private ValueCallback<Uri[]> upload;
    private String loadedOrigin;
    private int loadedRevision;
    private boolean destroyed;
    private long pageStartedAt;
    private int pageGeneration;
    private boolean workbenchReady, checkingPage;
    private String pageError;
    private volatile boolean bridgeTrusted;
    private Button restart;
    private volatile String exportRequest;
    private byte[] exportBytes;
    private volatile boolean exportWriting;
    private byte[] startupExport;
    /** 最近一次导出成功的目标 Uri —— 「打开文件位置」用它。 */
    private Uri lastExportUri;
    /** 最近一次导出的人类可读位置（`内部存储/Download/xxx.json`）。 */
    private String lastExportLocation = "";
    private final Runnable waitForServer = new Runnable() {
        @Override public void run() {
            if (destroyed) return;
            String origin = LocalApiService.origin;
            if (origin != null && !LocalApiService.starting &&
                    (!origin.equals(loadedOrigin) || loadedRevision != LocalApiService.revision)) {
                loadedOrigin = origin;
                loadedRevision = LocalApiService.revision;
                loadWorkbench();
            } else if (origin != null && !workbenchReady && !LocalApiService.starting) {
                checkWorkbench();
                if (pageStartedAt > 0 && SystemClock.elapsedRealtime() - pageStartedAt > 30000) {
                    setStartupText(bootTitle, "工作台加载超时");
                    setStartupText(status, "本地服务已启动，页面尚未完成初始化。可重新加载，或查看错误详情。");
                    progress.setVisibility(View.GONE); setStartupText(restart, "重新加载工作台");
                    restart.setVisibility(View.VISIBLE); details.setVisibility(View.VISIBLE);
                }
            } else if (origin == null) {
                showStartupPage();
                boolean failed = LocalApiService.error != null;
                setStartupText(bootTitle, failed ? "服务启动失败" : LocalApiService.starting ? "正在打开工作台" : "本地服务已停止");
                long elapsed = LocalApiService.starting ? Math.max(0, SystemClock.elapsedRealtime() - LocalApiService.startedAt) / 1000 : 0;
                boolean slow = elapsed >= 120;
                setStartupText(status, failed ? "请重试启动。若仍无法打开，可查看错误详情。" : LocalApiService.starting ? LocalApiService.startupStage + "\n已等待 " + elapsed + " 秒" + (slow ? "\n启动长时间未完成。请关闭应用后重新打开，无需清除数据。" : "") : "点击下方按钮，继续使用手机本地 API。");
                progress.setVisibility(LocalApiService.starting && !slow ? View.VISIBLE : View.GONE);
                setStartupText(restart, "启动服务");
                restart.setVisibility(LocalApiService.starting ? View.GONE : View.VISIBLE);
                details.setVisibility(failed || elapsed >= 30 ? View.VISIBLE : View.GONE);
                if (loadedOrigin != null) { loadedOrigin = null; web.loadUrl("about:blank"); }
            }
            handler.postDelayed(this, 500);
        }
    };

    private static void setStartupText(TextView view, String text) {
        if (!android.text.TextUtils.equals(view.getText(), text)) view.setText(text);
    }

    private void cancelStartupTransition() {
        boot.animate().withEndAction(null).cancel();
        web.animate().cancel();
        boot.setAlpha(1f);
        web.setAlpha(1f);
    }

    private void showStartupPage() {
        cancelStartupTransition();
        boot.setVisibility(View.VISIBLE);
    }

    private void enterWorkbench() {
        cancelStartupTransition();
        boolean animate = !startupTransitionShown && (Build.VERSION.SDK_INT >= 26
            ? android.animation.ValueAnimator.areAnimatorsEnabled()
            : android.provider.Settings.Global.getFloat(getContentResolver(),
                android.provider.Settings.Global.ANIMATOR_DURATION_SCALE, 1f) > 0f);
        // One entrance per app process; returning from the background or reloading stays immediate.
        startupTransitionShown = true;
        if (!animate) {
            boot.setVisibility(View.GONE);
            return;
        }
        final int expected = pageGeneration;
        web.setAlpha(0f);
        web.animate().alpha(1f).setDuration(320)
            .setInterpolator(new android.view.animation.AccelerateDecelerateInterpolator()).start();
        boot.animate().alpha(0f).setDuration(320)
            .setInterpolator(new android.view.animation.AccelerateDecelerateInterpolator())
            .withEndAction(() -> {
                if (!destroyed && expected == pageGeneration && workbenchReady) {
                    boot.setVisibility(View.GONE);
                    boot.setAlpha(1f);
                }
            }).start();
    }

    private void loadWorkbench() {
        pageGeneration++; workbenchReady = false; checkingPage = false; pageError = null;
        pageStartedAt = SystemClock.elapsedRealtime();
        setStartupText(bootTitle, "正在加载工作台"); setStartupText(status, "本地服务已启动，正在初始化页面…");
        showStartupPage(); progress.setVisibility(View.VISIBLE);
        restart.setVisibility(View.GONE); details.setVisibility(View.GONE);
        web.loadUrl(loadedOrigin + "/admin?desktop=1&android=1");
    }

    private void checkWorkbench() {
        if (checkingPage || workbenchReady || !isAdmin(web.getUrl()) || LocalApiService.token == null) return;
        checkingPage = true;
        final int expected = pageGeneration;
        String script = "(function(){try{if(!window.WBMobile || typeof window.WBMobile.initialize !== 'function')return 'waiting';" +
            "WBMobile.initialize(" + JSONObject.quote(LocalApiService.token) + ");" +
            "var app=document.getElementById('app');return app&&!app.classList.contains('hidden')?'ready':'waiting';" +
            "}catch(e){return 'error:'+String(e.name)+': '+String(e.message);}})()";
        web.evaluateJavascript(script, value -> {
            if (destroyed || expected != pageGeneration) return;
            checkingPage = false;
            try {
                String result = String.valueOf(new org.json.JSONTokener(value).nextValue());
                if ("ready".equals(result)) { workbenchReady = true; LocalApiService.noteStartup("工作台初始化完成"); enterWorkbench(); }
                else if (result.startsWith("error:")) pageError = result.substring(6);
            } catch (Exception ignored) { pageError = "无法读取页面初始化结果"; }
        });
    }

    private String startupDetails() {
        android.content.pm.PackageInfo info = Build.VERSION.SDK_INT >= 26 ? WebView.getCurrentWebViewPackage() : null;
        return "MiraiHub 启动诊断\n时间：" + new java.util.Date() + "\n版本：" + BuildConfig.VERSION_NAME + "\n阶段：" + LocalApiService.startupStage + "\n" +
            "服务启动：" + (LocalApiService.starting ? "进行中" : LocalApiService.origin == null ? "未就绪" : "已就绪") + "\n页面初始化：" + (workbenchReady ? "已完成" : "未完成") + "\n" +
            "服务等待：" + (LocalApiService.startedAt == 0 ? 0 : Math.max(0, SystemClock.elapsedRealtime() - LocalApiService.startedAt) / 1000) + " 秒\n" +
            "系统：Android " + Build.VERSION.RELEASE + "\nWebView：" + (info == null ? "系统内置" : info.packageName + " " + info.versionName) + "\n" +
            (LocalApiService.error == null ? "" : LocalApiService.error + "\n") +
            (pageError == null ? "" : "页面错误：" + LocalApiService.safeDiagnostic(pageError) + "\n") +
            "\n启动阶段记录：\n" + LocalApiService.startupHistory() + "\n\n" +
            "若服务已启动但页面无法初始化，请更新 Android System WebView / Chrome 后重试。无需清除账号数据。";
    }

    private void showStartupDiagnostic() {
        final String report = LocalApiService.safeDiagnostic(startupDetails());
        TextView content = new TextView(this);
        content.setText(report); content.setTextSize(13); content.setTextIsSelectable(true);
        content.setPadding(dp(20), dp(12), dp(20), dp(12));
        ScrollView scroll = new ScrollView(this); scroll.addView(content);
        new android.app.AlertDialog.Builder(this).setTitle("启动诊断").setView(scroll)
            .setPositiveButton("复制诊断", (dialog, which) -> {
                ((ClipboardManager)getSystemService(CLIPBOARD_SERVICE)).setPrimaryClip(ClipData.newPlainText("启动诊断", report));
                Toast.makeText(this, "启动诊断已复制", Toast.LENGTH_SHORT).show();
            }).setNeutralButton("导出文件", (dialog, which) -> {
                startupExport = report.getBytes(StandardCharsets.UTF_8);
                try { startActivityForResult(new Intent(Intent.ACTION_CREATE_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE)
                    .setType("text/plain").putExtra(Intent.EXTRA_TITLE, "miraihub-startup-diagnostic.txt"), 13); }
                catch (Exception e) { startupExport = null; Toast.makeText(this, "无法打开文件保存器，请复制诊断", Toast.LENGTH_LONG).show(); }
            }).setNegativeButton("关闭", null).show();
    }

    @Override public void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        getWindow().setStatusBarColor(Color.TRANSPARENT);
        getWindow().setNavigationBarColor(Color.TRANSPARENT);
        if (Build.VERSION.SDK_INT >= 29) {
            getWindow().setStatusBarContrastEnforced(false);
            getWindow().setNavigationBarContrastEnforced(false);
        }
        if (Build.VERSION.SDK_INT >= 30) getWindow().setDecorFitsSystemWindows(false);
        FrameLayout layout = new FrameLayout(this);
        layout.setOnApplyWindowInsetsListener((view, insets) -> {
            int top, left, right, bottom;
            if (Build.VERSION.SDK_INT >= 30) {
                android.graphics.Insets bars = insets.getInsets(WindowInsets.Type.systemBars() | WindowInsets.Type.displayCutout());
                android.graphics.Insets keyboard = insets.getInsets(WindowInsets.Type.ime());
                top = bars.top; left = bars.left; right = bars.right; bottom = Math.max(bars.bottom, keyboard.bottom);
            } else {
                top = insets.getSystemWindowInsetTop(); left = insets.getSystemWindowInsetLeft();
                right = insets.getSystemWindowInsetRight(); bottom = insets.getSystemWindowInsetBottom();
            }
            // 沉浸式：WebView 铺满全屏，页面内容画进状态栏下面（顶栏用
            // --wb-safe-top 让出自己的位置），状态栏不再留一条窗口底色的
            // 空带 —— 之前在这里垫 top padding，深色页面顶上永远横一条浅色
            // 窗口背景（用户反馈的「分裂感」）。键盘与导航条仍由原生兜底：
            // CSS 的 env(safe-area-inset-bottom) 在部分 WebView 上不可靠。
            view.setPadding(left, 0, right, bottom);
            applySafeTop(top);
            if (boot != null) boot.setPadding(0, top, 0, 0);
            return insets;
        });
        web = new WebView(this);
        WebView.setWebContentsDebuggingEnabled(BuildConfig.DEBUG);
        layout.addView(web, new FrameLayout.LayoutParams(-1, -1));
        // 初始按系统深色模式来；进工作台后由页面主题（WBMobile.setTheme）接管。
        applySystemTheme(isSystemDark());
        boot = new FrameLayout(this);
        // Keep diagnostics reachable on small screens and in landscape.
        ScrollView bootScroll = new ScrollView(this);
        bootScroll.setFillViewport(true); bootScroll.setClipToPadding(false);
        bootScroll.setPadding(dp(20), dp(24), dp(20), dp(24));
        FrameLayout bootContent = new FrameLayout(this);
        bootScroll.addView(bootContent, new ScrollView.LayoutParams(-1, -2));
        boot.addView(bootScroll, new FrameLayout.LayoutParams(-1, -1));
        card = new LinearLayout(this);
        card.setOrientation(LinearLayout.VERTICAL);
        card.setGravity(Gravity.CENTER_HORIZONTAL);
        card.setPadding(dp(26), dp(28), dp(26), dp(26));
        card.setElevation(dp(2));
        int width = Math.min(dp(380), getResources().getDisplayMetrics().widthPixels - dp(40));
        FrameLayout.LayoutParams cardParams = new FrameLayout.LayoutParams(width, -2, Gravity.CENTER);
        bootContent.addView(card, cardParams);
        LinearLayout brandRow = new LinearLayout(this);
        brandRow.setGravity(Gravity.CENTER_VERTICAL);
        bootMark = new BootArtwork(this, false);
        brandRow.addView(bootMark, new LinearLayout.LayoutParams(dp(40), dp(40)));
        LinearLayout brandText = new LinearLayout(this); brandText.setOrientation(LinearLayout.VERTICAL);
        brandText.setPadding(dp(12), 0, 0, 0);
        bootBrand = new TextView(this);
        bootBrand.setText("MiraiHub"); bootBrand.setTextSize(20); bootBrand.setTypeface(null, Typeface.BOLD);
        brandText.addView(bootBrand);
        bootTag = new TextView(this); bootTag.setText("多平台账号调度台"); bootTag.setTextSize(10);
        bootTag.setPadding(0, dp(3), 0, 0); brandText.addView(bootTag);
        brandRow.addView(brandText); card.addView(brandRow, new LinearLayout.LayoutParams(-1, -2));
        bootOrbit = new BootArtwork(this, true);
        LinearLayout.LayoutParams orbitParams = new LinearLayout.LayoutParams(-1, dp(154));
        orbitParams.topMargin = dp(16); card.addView(bootOrbit, orbitParams);
        bootTitle = new TextView(this);
        setStartupText(bootTitle, "正在打开工作台"); bootTitle.setTextSize(22);
        bootTitle.setGravity(Gravity.CENTER);
        card.addView(bootTitle);
        status = new TextView(this);
        setStartupText(status, "正在准备本地服务\n就绪后将自动进入工作台");
        status.setTextSize(12); status.setGravity(Gravity.CENTER);
        status.setLineSpacing(dp(5), 1);
        status.setPadding(0, dp(12), 0, dp(20)); card.addView(status);
        progress = new ProgressBar(this, null, android.R.attr.progressBarStyleHorizontal);
        progress.setIndeterminate(true);
        progress.setIndeterminateTintList(android.content.res.ColorStateList.valueOf(Color.rgb(65, 118, 230)));
        card.addView(progress, new LinearLayout.LayoutParams(-1, dp(3)));
        restart = new Button(this);
        setStartupText(restart, "启动服务");
        restart.setTextSize(13); restart.setAllCaps(false);
        GradientDrawable action = new GradientDrawable();
        action.setColor(Color.rgb(75, 101, 123)); action.setCornerRadius(dp(10));
        restart.setBackground(action); restart.setVisibility(View.GONE);
        restart.setOnClickListener(view -> {
            if (LocalApiService.origin != null && !LocalApiService.starting) loadWorkbench();
            else startLocalService(true);
        });
        card.addView(restart, new LinearLayout.LayoutParams(-1, dp(48)));
        details = new Button(this);
        details.setText("启动诊断 · 复制或导出"); details.setTextSize(12);
        details.setBackgroundColor(Color.TRANSPARENT); details.setVisibility(View.GONE);
        details.setOnClickListener(view -> showStartupDiagnostic());
        card.addView(details);
        footnote = new TextView(this);
        footnote.setText("本地运行 · 无需登录管理台\n首次启动可能稍慢，请保留账号数据\nMiraiHub · v" + BuildConfig.VERSION_NAME);
        footnote.setTextSize(11); footnote.setGravity(Gravity.CENTER); footnote.setLineSpacing(dp(5), 1);
        footnote.setPadding(0, dp(22), 0, 0); card.addView(footnote);
        layout.addView(boot, new FrameLayout.LayoutParams(-1, -1));
        setContentView(layout);
        // 卡片控件此时才建好：初始换肤在 onCreate 里 applySystemTheme 的那次
        // 调用发生时 boot 还是 null（applyBootTheme 直接返回），这里补上。
        applyBootTheme(isSystemDark());
        layout.requestApplyInsets();
        web.getSettings().setJavaScriptEnabled(true);
        web.getSettings().setDomStorageEnabled(true);
        // Local assets change with APK upgrades, even while the origin stays fixed.
        web.getSettings().setCacheMode(WebSettings.LOAD_NO_CACHE);
        web.getSettings().setAllowFileAccess(false);
        web.getSettings().setAllowContentAccess(true);
        web.getSettings().setSupportMultipleWindows(true);
        web.getSettings().setJavaScriptCanOpenWindowsAutomatically(false);
        web.getSettings().setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        web.addJavascriptInterface(new MobileBridge(), "WBAndroid");
        web.setWebViewClient(new WebViewClient() {
            @Override public void onPageStarted(WebView view, String url, android.graphics.Bitmap icon) {
                bridgeTrusted = isAdmin(url);
                // 新文档没有上次注入的 --wb-safe-top，落页第一时间补上。
                injectSafeTop();
                if (bridgeTrusted) {
                    pageGeneration++; workbenchReady = false; checkingPage = false; pageError = null;
                    pageStartedAt = SystemClock.elapsedRealtime();
                    showStartupPage(); progress.setVisibility(View.VISIBLE);
                    setStartupText(bootTitle, "正在加载工作台"); setStartupText(status, "正在确认页面初始化…");
                    restart.setVisibility(View.GONE); details.setVisibility(View.GONE);
                }
            }
            @Override public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                return route(request.getUrl());
            }
            @Override public void onPageFinished(WebView view, String url) {
                injectSafeTop();
                if (isAdmin(url)) checkWorkbench();
            }
            @Override public void onPageCommitVisible(WebView view, String url) {
                if (isAdmin(url)) checkWorkbench();
            }
            @Override public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
                if (request.isForMainFrame()) {
                    pageError = "WebView " + error.getErrorCode() + ": " + error.getDescription();
                    setStartupText(bootTitle, "工作台连接失败"); setStartupText(status, "请点击重试重新连接本地服务。");
                    progress.setVisibility(View.GONE); setStartupText(restart, "重新连接"); restart.setVisibility(View.VISIBLE); details.setVisibility(View.VISIBLE);
                    showStartupPage();
                }
            }
        });
        web.setWebChromeClient(new WebChromeClient() {
            @Override public boolean onConsoleMessage(ConsoleMessage message) {
                if (message.messageLevel() == ConsoleMessage.MessageLevel.ERROR && isAdmin(web.getUrl())) {
                    String text = message.message();
                    // Retain script locations, never console values or tokens.
                    pageError = "脚本执行失败：" + Uri.parse(message.sourceId()).getPath() + ":" + message.lineNumber() +
                        (text.startsWith("Uncaught SyntaxError") ? "（WebView 不支持页面语法，请更新系统 WebView）" : "");
                }
                return true;
            }
            @Override public boolean onCreateWindow(WebView view, boolean dialog, boolean userGesture, Message message) {
                if (!userGesture) return false;
                WebView popup = new WebView(MainActivity.this);
                popup.setWebViewClient(new WebViewClient() {
                    private boolean opened;
                    private void open(String url) { if (!opened) { opened = true; external(Uri.parse(url)); popup.destroy(); } }
                    @Override public boolean shouldOverrideUrlLoading(WebView v, WebResourceRequest r) { open(r.getUrl().toString()); return true; }
                    @Override public void onPageStarted(WebView v, String url, android.graphics.Bitmap icon) { if (!"about:blank".equals(url)) open(url); }
                });
                ((WebView.WebViewTransport) message.obj).setWebView(popup); message.sendToTarget(); return true;
            }
            @Override public boolean onShowFileChooser(WebView view, ValueCallback<Uri[]> callback, FileChooserParams params) {
                if (upload != null) upload.onReceiveValue(null);
                upload = callback;
                Intent intent = new Intent(Intent.ACTION_GET_CONTENT).setType("*/*").addCategory(Intent.CATEGORY_OPENABLE);
                intent.putExtra(Intent.EXTRA_ALLOW_MULTIPLE, params.getMode() == FileChooserParams.MODE_OPEN_MULTIPLE);
                try { startActivityForResult(Intent.createChooser(intent, "选择账号备份"), 10); return true; }
                catch (ActivityNotFoundException e) { upload.onReceiveValue(null); upload = null; return false; }
            }
        });
        if (Build.VERSION.SDK_INT >= 33 && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED)
            requestPermissions(new String[]{Manifest.permission.POST_NOTIFICATIONS}, 11);
        startLocalService();
        handler.post(waitForServer);
    }

    private void startLocalService() {
        startLocalService(false);
    }

    private void startLocalService(boolean recover) {
        Intent service = new Intent(this, LocalApiService.class);
        if (recover) service.setAction("restart");
        try {
            if (Build.VERSION.SDK_INT >= 26) startForegroundService(service); else startService(service);
        } catch (RuntimeException e) {
            LocalApiService.starting = false;
            LocalApiService.error = "系统未能启动前台服务：" + e.getMessage();
        }
    }

    public class MobileBridge {
        @JavascriptInterface public void setTheme(String theme) {
            if (bridgeTrusted) handler.post(() -> { if (!destroyed) applySystemTheme("dark".equals(theme)); });
        }
        @JavascriptInterface public String sessionToken() {
            return bridgeTrusted && LocalApiService.token != null ? LocalApiService.token : "";
        }
        @JavascriptInterface public synchronized boolean saveText(String request, String filename, String text, String mime) {
            if (!bridgeTrusted || destroyed || request == null || !request.matches("[0-9]{1,10}") || exportRequest != null || exportWriting || text == null) return false;
            byte[] bytes = text.getBytes(StandardCharsets.UTF_8);
            if (bytes.length > 32 * 1024 * 1024) return false;
            String safe = filename == null ? "miraihub-export.info" : filename.replaceAll("[\\\\/:*?\"<>|\\p{Cntrl}]", "_");
            if (safe.length() > 120) safe = safe.substring(0, 120);
            if (!safe.endsWith(".info") && !safe.endsWith(".json") && !safe.endsWith(".jsonl") && !safe.endsWith(".csv") && !safe.endsWith(".txt")) safe += ".info";
            exportRequest = request;
            exportBytes = bytes;
            final String title = safe;
            final String type = "text/csv".equals(mime) ? "text/csv" : "application/x-ndjson".equals(mime) ? "application/x-ndjson" : "text/plain".equals(mime) ? "text/plain" : "application/json";
            handler.post(() -> {
                if (destroyed) return;
                Intent intent = new Intent(Intent.ACTION_CREATE_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE)
                    .setType(type).putExtra(Intent.EXTRA_TITLE, title);
                try { startActivityForResult(intent, 12); }
                catch (RuntimeException e) { finishExport(false, "无法打开系统文件保存器"); }
            });
            return true;
        }
        @JavascriptInterface public String status() {
            if (!bridgeTrusted) return "{}";
            JSONObject data = new JSONObject();
            try {
                android.app.NotificationManager manager = getSystemService(android.app.NotificationManager.class);
                boolean notifications = manager.areNotificationsEnabled();
                if (Build.VERSION.SDK_INT >= 26) {
                    android.app.NotificationChannel channel = manager.getNotificationChannel("local-api");
                    notifications &= channel != null && channel.getImportance() != android.app.NotificationManager.IMPORTANCE_NONE;
                }
                PowerManager power = (PowerManager) getSystemService(POWER_SERVICE);
                data.put("registered", LocalApiService.registered);
                data.put("starting", LocalApiService.starting);
                data.put("last_healthy", LocalApiService.lastHealthy);
                data.put("notifications", notifications);
                data.put("battery_unrestricted", power.isIgnoringBatteryOptimizations(getPackageName()));
                android.app.ActivityManager activity = (android.app.ActivityManager) getSystemService(ACTIVITY_SERVICE);
                data.put("background_restricted", Build.VERSION.SDK_INT >= 28 && activity.isBackgroundRestricted());
                data.put("power_save", power.isPowerSaveMode());
                data.put("wake_lock", LocalApiService.wakeLockHeld());
                data.put("keeper_enabled", ServiceKeeper.enabled(MainActivity.this));
                data.put("interrupts", ServiceKeeper.interrupts(MainActivity.this));
                data.put("last_interrupt", ServiceKeeper.lastInterrupt(MainActivity.this));
                data.put("origin", LocalApiService.origin);
                data.put("error", LocalApiService.error);
            } catch (Exception ignored) { }
            return data.toString();
        }
        @JavascriptInterface public void restartService() {
            if (bridgeTrusted) handler.post(() -> { if (!destroyed) startLocalService(true); });
        }
        /** 打开最近一次导出的文件（「打开文件位置」按钮的 JS 入口）。 */
        @JavascriptInterface public void revealLastExport() {
            if (bridgeTrusted) handler.post(() -> { if (!destroyed) openLastExport(); });
        }
        /** 最近一次导出的可读位置；没导出过返回空串。 */
        @JavascriptInterface public String lastExportPath() {
            return bridgeTrusted ? lastExportLocation : "";
        }
        @JavascriptInterface public void openSystemSettings(String section) {
            if (!bridgeTrusted) return;
            handler.post(() -> {
                if (destroyed) return;
                Intent intent;
                if ("notifications".equals(section) && Build.VERSION.SDK_INT >= 26) {
                    intent = new Intent(android.provider.Settings.ACTION_APP_NOTIFICATION_SETTINGS)
                        .putExtra(android.provider.Settings.EXTRA_APP_PACKAGE, getPackageName());
                } else if ("battery".equals(section)) {
                    PowerManager power = (PowerManager) getSystemService(POWER_SERVICE);
                    if (power.isIgnoringBatteryOptimizations(getPackageName())) {
                        intent = new Intent(android.provider.Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS);
                    } else {
                        intent = new Intent(android.provider.Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS,
                                            Uri.parse("package:" + getPackageName()));
                    }
                } else if ("startup".equals(section) && selfStartIntent() != null) {
                    intent = selfStartIntent();
                } else {
                    intent = new Intent(android.provider.Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
                                        Uri.parse("package:" + getPackageName()));
                }
                try { startActivity(intent); }
                catch (RuntimeException e) {
                    try { startActivity(new Intent(android.provider.Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
                                                  Uri.parse("package:" + getPackageName()))); }
                    catch (RuntimeException ignored) { Toast.makeText(MainActivity.this, "无法打开系统设置", Toast.LENGTH_SHORT).show(); }
                }
            });
        }
    }

    private int dp(int value) { return Math.round(value * getResources().getDisplayMetrics().density); }

    /**
     * 国产 ROM 的「自启动 / 关联启动」管理页。
     *
     * 这些页面不在公开 SDK 里，只能按类名猜；猜不中就返回 null，
     * 调用方退回应用详情页 —— 用户至少还能手动摸过去。
     * 顺序按机型常见度排，ColorOS 放最前（issue #37 的复现机是 OPPO）。
     */
    private Intent selfStartIntent() {
        String[][] routes = new String[][]{
            {"com.coloros.safecenter", "com.coloros.safecenter.permission.startup.StartupAppListActivity"},
            {"com.coloros.safecenter", "com.coloros.safecenter.startupapp.StartupAppListActivity"},
            {"com.oplus.safecenter", "com.oplus.safecenter.startupapp.StartupAppListActivity"},
            {"com.oplus.battery", "com.oplus.powermanager.fuelgaue.PowerUsageModelActivity"},
            {"com.miui.securitycenter", "com.miui.permcenter.autostart.AutoStartManagementActivity"},
            {"com.huawei.systemmanager", "com.huawei.systemmanager.startupmgr.ui.StartupNormalAppListActivity"},
            {"com.vivo.permissionmanager", "com.vivo.permissionmanager.activity.BgStartUpManagerActivity"},
            {"com.samsung.android.lool", "com.samsung.android.sm.ui.battery.BatteryActivity"},
        };
        for (String[] route : routes) {
            try {
                Intent intent = new Intent().setClassName(route[0], route[1]);
                if (getPackageManager().resolveActivity(intent, 0) != null) return intent;
            } catch (Exception ignored) { }
        }
        return null;
    }

    private boolean isAdmin(String url) {
        if (loadedOrigin == null || url == null) return false;
        Uri uri = Uri.parse(url);
        return "http".equals(uri.getScheme()) && "127.0.0.1".equals(uri.getHost())
            && uri.getPort() == Uri.parse(loadedOrigin).getPort() && "/admin".equals(uri.getPath());
    }
    private boolean route(Uri uri) {
        if (isAdmin(uri.toString())) return false;
        external(uri); return true;
    }
    private void external(Uri uri) {
        if (!"https".equals(uri.getScheme()) && !"http".equals(uri.getScheme())) return;
        try { startActivity(new Intent(Intent.ACTION_VIEW, uri).addCategory(Intent.CATEGORY_BROWSABLE)); }
        catch (ActivityNotFoundException e) { Toast.makeText(this, "请先安装浏览器", Toast.LENGTH_SHORT).show(); }
    }
    @Override protected void onResume() {
        super.onResume();
        // 只在「服务确实不在了」时补一次启动。
        // 每次 onResume 都无条件 startForegroundService，会和看门狗抢着重建服务，
        // 通知跟着闪一下 —— 这就是 issue #37 里「一回到前台就重启服务」的观感来源。
        if (web != null && (!LocalApiService.registered
                || (LocalApiService.origin == null && !LocalApiService.starting))) startLocalService();
        if (web != null) web.evaluateJavascript("window.dispatchEvent(new Event('wb-shell-resume'))", null);
        if (LocalApiService.origin != null && Python.isStarted()) new Thread(() -> {
            try {
                String refreshed = Python.getInstance().getModule("android_runtime").callAttr("session_token").toString();
                if (!refreshed.isEmpty()) {
                    LocalApiService.token = refreshed;
                    handler.post(() -> {
                        if (!destroyed && isAdmin(web.getUrl())) web.evaluateJavascript("window.WBMobile && WBMobile.initialize(" + JSONObject.quote(refreshed) + ")", null);
                    });
                }
            } catch (Exception ignored) { }
        }, "workbuddy-session-refresh").start();
    }
    @Override protected void onActivityResult(int request, int result, Intent data) {
        super.onActivityResult(request, result, data);
        if (request == 13) {
            final byte[] bytes = startupExport; startupExport = null;
            if (result == RESULT_OK && data != null && data.getData() != null && bytes != null) {
                final Uri uri = data.getData();
                new Thread(() -> {
                    boolean ok = false;
                    try (OutputStream stream = getContentResolver().openOutputStream(uri)) {
                        if (stream != null) { stream.write(bytes); ok = true; }
                    } catch (Exception ignored) { }
                    final boolean saved = ok;
                    handler.post(() -> Toast.makeText(this, saved ? "启动诊断已保存" : "保存失败，请复制诊断", Toast.LENGTH_LONG).show());
                }, "workbuddy-startup-export").start();
            }
            return;
        }
        if (request == 10 && upload != null) {
            Uri[] selected = null;
            if (result == RESULT_OK && data != null && data.getClipData() != null) {
                ClipData clips = data.getClipData();
                selected = new Uri[clips.getItemCount()];
                for (int i = 0; i < clips.getItemCount(); i++) selected[i] = clips.getItemAt(i).getUri();
            } else selected = WebChromeClient.FileChooserParams.parseResult(result, data);
            upload.onReceiveValue(selected); upload = null;
        }
        if (request == 12 && exportRequest != null) {
            if (result != RESULT_OK || data == null || data.getData() == null) {
                finishExport(false, "已取消保存");
                return;
            }
            final Uri target = data.getData();
            final byte[] content = exportBytes;
            final String location = describeDocument(target);
            exportWriting = true;
            new Thread(() -> {
                boolean success = false;
                try (OutputStream output = getContentResolver().openOutputStream(target, "wt")) {
                    if (output == null || content == null) throw new java.io.IOException("No writable document");
                    output.write(content);
                    output.flush();
                    success = true;
                } catch (Exception e) {
                    success = false;
                    android.util.Log.e("WorkBuddyExport", "Document write failed: " + e.getClass().getSimpleName());
                }
                final boolean saved = success;
                handler.post(() -> {
                    if (saved) {
                        lastExportUri = target;
                        lastExportLocation = location;
                    }
                    finishExport(saved, saved
                        ? "已保存到 " + location
                        : "文件写入失败，请更换保存位置");
                    if (saved) showExportDoneDialog(location);
                });
            }, "workbuddy-file-export").start();
        }
    }

    /**
     * 把 SAF 的 content Uri 翻译成人能看懂的位置。
     *
     * `ACTION_CREATE_DOCUMENT` 返回的是 document provider 的 Uri
     * （`content://com.android.externalstorage.documents/document/primary%3ADownload%2Fa.json`），
     * 直接展示这串东西等于没说 —— 用户要的是「我能在哪找到它」。
     */
    private String describeDocument(Uri uri) {
        String authority = uri == null ? "" : String.valueOf(uri.getAuthority());
        String docId = "";
        try { docId = android.provider.DocumentsContract.getDocumentId(uri); }
        catch (Exception ignored) { }
        String name = queryDisplayName(uri);
        if (docId == null) docId = "";
        if (docId.startsWith("primary:")) {
            return "内部存储/" + docId.substring("primary:".length());
        }
        if (docId.startsWith("home:")) {
            return "文档/" + docId.substring("home:".length());
        }
        if (docId.contains(":") && !authority.contains("downloads")) {
            // 形如 `1A2B-3C4D:Download/a.json` —— 可移动存储
            int split = docId.indexOf(':');
            return "存储卡(" + docId.substring(0, split) + ")/" + docId.substring(split + 1);
        }
        if (authority.contains("downloads")) {
            return "下载/" + (name.isEmpty() ? docId : name);
        }
        if (!name.isEmpty()) return name;
        return docId.isEmpty() ? String.valueOf(uri) : docId;
    }

    private String queryDisplayName(Uri uri) {
        if (uri == null) return "";
        try (android.database.Cursor cursor = getContentResolver().query(
                uri, new String[]{android.provider.OpenableColumns.DISPLAY_NAME}, null, null, null)) {
            if (cursor != null && cursor.moveToFirst()) {
                String value = cursor.getString(0);
                return value == null ? "" : value;
            }
        } catch (Exception ignored) { }
        return "";
    }

    /** 导出完成弹窗：明确写清保存位置，并给「打开文件位置」。 */
    private void showExportDoneDialog(String location) {
        if (destroyed || isFinishing()) return;
        try {
            new AlertDialog.Builder(this)
                .setTitle("导出完成")
                .setMessage("文件已保存到：\n" + location
                    + "\n\n点「打开文件位置」可以直接跳到该文件。")
                .setPositiveButton("打开文件位置", (dialog, which) -> openLastExport())
                .setNegativeButton("关闭", null)
                .show();
        } catch (Exception ignored) { }
    }

    /**
     * 打开最近一次导出的文件。
     *
     * 用 `ACTION_VIEW` 而不是去猜一个目录路径：Android 10+ 的分区存储里
     * 应用拿不到「打开 Downloads 目录」的通用 Intent，但**打开这个文件本身**
     * 一定能落到系统文件管理器 / 对应查看器，用户从那里能返回所在目录。
     */
    private void openLastExport() {
        Uri uri = lastExportUri;
        if (uri == null) {
            Toast.makeText(this, "还没有导出过文件", Toast.LENGTH_SHORT).show();
            return;
        }
        try {
            Intent view = new Intent(Intent.ACTION_VIEW)
                .setDataAndType(uri, "application/octet-stream")
                .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION
                          | Intent.FLAG_ACTIVITY_NEW_TASK);
            startActivity(Intent.createChooser(view, "打开导出文件"));
        } catch (Exception e) {
            // 没有能打开它的查看器：退回文件管理器首页并把路径念出来。
            Toast.makeText(this, lastExportLocation, Toast.LENGTH_LONG).show();
            try {
                startActivity(new Intent(android.provider.Settings.ACTION_INTERNAL_STORAGE_SETTINGS));
            } catch (Exception ignored) { }
        }
    }
    private void finishExport(boolean success, String message) {
        String id = exportRequest;
        exportRequest = null; exportBytes = null; exportWriting = false;
        if (!destroyed && bridgeTrusted && id != null)
            web.evaluateJavascript("window.WBMobile && WBMobile.saveResult(" + JSONObject.quote(id) + "," + success + "," + JSONObject.quote(message) + ")", null);
    }
    @Override public void onBackPressed() {
        if (web != null && isAdmin(web.getUrl())) web.evaluateJavascript("if(document.querySelector('dialog[open]'))document.querySelector('dialog[open]').close();else if(!document.getElementById('modal').classList.contains('hidden'))closeModal();else closeSideMenu();", null);
        else super.onBackPressed();
    }
    @Override protected void onDestroy() {
        destroyed = true; handler.removeCallbacksAndMessages(null);
        if (boot != null && web != null) cancelStartupTransition();
        bridgeTrusted = false;
        if (upload != null) upload.onReceiveValue(null);
        if (web != null) web.destroy();
        super.onDestroy();
    }
}
