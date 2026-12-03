// おうちモニター for Nintendo Switch (homebrew, libnx + SDL2)
// Mac の電力画面サーバー (/api/ipad) を 10 秒ごとに読んで表示する。表示のみ（操作はしない）。
//   L / R : 画面切り替え（電気 / グラフ / 部屋）
//   Y     : すぐ読み直す
//   +     : 終了
// 設定: sdmc:/switch/ouchi-monitor/config.txt に host=192.168.1.10 / port=8765 を書けば変更できる。

#include <switch.h>
#include <SDL.h>
#include <SDL_ttf.h>
#include <jansson.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdarg.h>
#include <math.h>
#include <time.h>
#include <unistd.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <netdb.h>
#include <fcntl.h>
#include <poll.h>
#include <errno.h>

#define W 1280
#define H 720
#define CONFIG_PATH "sdmc:/switch/ouchi-monitor/config.txt"
#define FETCH_INTERVAL_MS 10000

// ------------------------------------------------------------------ 設定
static char g_host[128] = "192.168.1.10";
static int g_port = 8765;
static char g_path[128] = "/api/ipad";
static double g_panel_kw = 8.04;

static void trim(char *s) {
    char *p = s;
    while (*p == ' ' || *p == '\t') p++;
    memmove(s, p, strlen(p) + 1);
    size_t n = strlen(s);
    while (n && (s[n - 1] == '\n' || s[n - 1] == '\r' || s[n - 1] == ' ' || s[n - 1] == '\t')) s[--n] = 0;
}

static void load_config(void) {
    FILE *f = fopen(CONFIG_PATH, "r");
    if (!f) return;
    char line[256];
    while (fgets(line, sizeof line, f)) {
        trim(line);
        if (!line[0] || line[0] == '#') continue;
        char *eq = strchr(line, '=');
        if (!eq) continue;
        *eq = 0;
        char *k = line, *v = eq + 1;
        trim(k); trim(v);
        if (!strcmp(k, "host")) snprintf(g_host, sizeof g_host, "%s", v);
        else if (!strcmp(k, "port")) g_port = atoi(v);
        else if (!strcmp(k, "path")) snprintf(g_path, sizeof g_path, "%s", v);
        else if (!strcmp(k, "panel_kw")) g_panel_kw = atof(v);
    }
    fclose(f);
}

// ------------------------------------------------------------------ 通信（別スレッド）
static pthread_mutex_t g_lock = PTHREAD_MUTEX_INITIALIZER;
static json_t *g_data = NULL;          // 最後に読めた /api/ipad
static volatile int g_running = 1;
static volatile int g_force = 0;
static volatile int g_dirty = 1;
static volatile u32 g_last_ok = 0;     // SDL_GetTicks
static volatile int g_have_ok = 0;
static char g_err[160] = "";

static char *http_get(const char *host, int port, const char *path, size_t *outlen, char *err, size_t errlen) {
    char portstr[16];
    snprintf(portstr, sizeof portstr, "%d", port);
    struct addrinfo hints = {0}, *res = NULL;
    hints.ai_family = AF_INET;
    hints.ai_socktype = SOCK_STREAM;
    if (getaddrinfo(host, portstr, &hints, &res) != 0 || !res) {
        snprintf(err, errlen, "%s が見つかりません", host);
        return NULL;
    }
    int s = socket(res->ai_family, res->ai_socktype, res->ai_protocol);
    if (s < 0) { freeaddrinfo(res); snprintf(err, errlen, "socket エラー"); return NULL; }
    struct timeval tv = {6, 0};
    setsockopt(s, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof tv);
    setsockopt(s, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof tv);
    // 接続は 4 秒で見切る（Mac が寝ていても固まらないように）
    int fl = fcntl(s, F_GETFL, 0);
    fcntl(s, F_SETFL, fl | O_NONBLOCK);
    int cr = connect(s, res->ai_addr, res->ai_addrlen);
    if (cr != 0 && errno == EINPROGRESS) {
        struct pollfd pfd = {s, POLLOUT, 0};
        int soerr = 0; socklen_t sl = sizeof soerr;
        if (poll(&pfd, 1, 4000) == 1 && getsockopt(s, SOL_SOCKET, SO_ERROR, &soerr, &sl) == 0 && soerr == 0) cr = 0;
    }
    fcntl(s, F_SETFL, fl);
    if (cr != 0) {
        freeaddrinfo(res); close(s);
        snprintf(err, errlen, "Mac (%s:%d) につながりません", host, port);
        return NULL;
    }
    freeaddrinfo(res);
    char req[512];
    int n = snprintf(req, sizeof req, "GET %s HTTP/1.0\r\nHost: %s:%d\r\nUser-Agent: ouchi-monitor-switch\r\nConnection: close\r\n\r\n", path, host, port);
    if (send(s, req, n, 0) != n) { close(s); snprintf(err, errlen, "送信エラー"); return NULL; }
    size_t cap = 65536, len = 0;
    char *buf = malloc(cap);
    for (;;) {
        if (len + 8192 + 1 > cap) {
            if (cap >= 8 * 1024 * 1024) break;
            cap *= 2;
            buf = realloc(buf, cap);
        }
        ssize_t r = recv(s, buf + len, 8192, 0);
        if (r <= 0) break;
        len += r;
    }
    close(s);
    buf[len] = 0;
    char *body = strstr(buf, "\r\n\r\n");
    if (!body || strncmp(buf, "HTTP/1.", 7) != 0) { free(buf); snprintf(err, errlen, "返事が読めません"); return NULL; }
    int code = atoi(buf + 9);
    if (code != 200) { free(buf); snprintf(err, errlen, "Mac が %d を返しました", code); return NULL; }
    body += 4;
    *outlen = len - (body - buf);
    memmove(buf, body, *outlen + 1);
    return buf;
}

static void *fetch_thread(void *arg) {
    (void)arg;
    while (g_running) {
        char err[160] = "";
        size_t len = 0;
        char *body = http_get(g_host, g_port, g_path, &len, err, sizeof err);
        json_t *j = NULL;
        if (body) {
            json_error_t je;
            j = json_loadb(body, len, 0, &je);
            if (!j) snprintf(err, sizeof err, "データの形が読めません");
            free(body);
        }
        pthread_mutex_lock(&g_lock);
        if (j) {
            if (g_data) json_decref(g_data);
            g_data = j;
            g_err[0] = 0;
            g_last_ok = SDL_GetTicks();
            g_have_ok = 1;
        } else {
            snprintf(g_err, sizeof g_err, "%s", err);
        }
        pthread_mutex_unlock(&g_lock);
        g_dirty = 1;
        for (int i = 0; i < FETCH_INTERVAL_MS / 100 && g_running && !g_force; i++) usleep(100 * 1000);
        g_force = 0;
    }
    return NULL;
}

// ------------------------------------------------------------------ JSON の小道具
static json_t *jp(json_t *o, const char *path) {   // "power.solar_w" のように . でたどる
    char tmp[128];
    snprintf(tmp, sizeof tmp, "%s", path);
    char *save = NULL;
    for (char *k = strtok_r(tmp, ".", &save); k && o; k = strtok_r(NULL, ".", &save)) o = json_object_get(o, k);
    return o;
}
static int jnum(json_t *o, const char *path, double *out) {
    json_t *v = jp(o, path);
    if (!v || !json_is_number(v)) return 0;
    *out = json_number_value(v);
    return 1;
}
static const char *jstr(json_t *o, const char *path) {
    json_t *v = jp(o, path);
    return (v && json_is_string(v)) ? json_string_value(v) : NULL;
}

// ------------------------------------------------------------------ 描画の小道具
static SDL_Renderer *R;
static TTF_Font *F22, *F28, *F36, *F48, *F72, *F120;
static int OX = 0, OY = 0;   // 焼き付き防止の小さなずらし

typedef struct { Uint8 r, g, b; } Col;
static const Col C_BG = {16, 20, 28}, C_CARD = {30, 36, 48}, C_LINE = {58, 66, 82};
static const Col C_TEXT = {236, 240, 245}, C_MUTE = {140, 150, 166};
static const Col C_SOLAR = {255, 196, 0}, C_BATT = {80, 210, 120}, C_HOME = {255, 140, 66};
static const Col C_GRID = {90, 160, 255}, C_SELL = {80, 210, 120}, C_BUY = {255, 120, 90}, C_WARN = {255, 80, 80};

static void setc(Col c) { SDL_SetRenderDrawColor(R, c.r, c.g, c.b, 255); }
static void fill(int x, int y, int w, int h, Col c) { setc(c); SDL_Rect r = {x + OX, y + OY, w, h}; SDL_RenderFillRect(R, &r); }

static void rrect(int x, int y, int w, int h, int rad, Col c) {   // 角丸の四角
    setc(c);
    x += OX; y += OY;
    SDL_Rect mid = {x, y + rad, w, h - 2 * rad};
    SDL_RenderFillRect(R, &mid);
    for (int i = 0; i < rad; i++) {
        double dy = rad - i - 0.5;
        int dx = (int)(rad - sqrt((double)rad * rad - dy * dy));
        SDL_RenderDrawLine(R, x + dx, y + i, x + w - 1 - dx, y + i);
        SDL_RenderDrawLine(R, x + dx, y + h - 1 - i, x + w - 1 - dx, y + h - 1 - i);
    }
}

enum { AL = 0, AC = 1, AR = 2 };
static int text(TTF_Font *f, Col c, int x, int y, int align, const char *fmt, ...) {
    char s[512];
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(s, sizeof s, fmt, ap);
    va_end(ap);
    if (!s[0]) return 0;
    SDL_Color sc = {c.r, c.g, c.b, 255};
    SDL_Surface *surf = TTF_RenderUTF8_Blended(f, s, sc);
    if (!surf) return 0;
    SDL_Texture *t = SDL_CreateTextureFromSurface(R, surf);
    SDL_Rect d = {x + OX, y + OY, surf->w, surf->h};
    if (align == AC) d.x -= surf->w / 2;
    else if (align == AR) d.x -= surf->w;
    SDL_RenderCopy(R, t, NULL, &d);
    int w = surf->w;
    SDL_DestroyTexture(t);
    SDL_FreeSurface(surf);
    return w;
}

static void tri(float x1, float y1, float x2, float y2, float x3, float y3, Col c) {
    SDL_Vertex v[3];
    float px[3] = {x1, x2, x3}, py[3] = {y1, y2, y3};
    for (int i = 0; i < 3; i++) {
        v[i].position.x = px[i] + OX; v[i].position.y = py[i] + OY;
        v[i].color = (SDL_Color){c.r, c.g, c.b, 255};
        v[i].tex_coord.x = v[i].tex_coord.y = 0;
    }
    SDL_RenderGeometry(R, NULL, v, 3, NULL, 0);
}

static void arrow_right(int x, int y, int len, Col c) {   // 流れの矢印
    fill(x, y - 5, len - 22, 10, c);
    tri(x + len - 24, y - 18, x + len, y, x + len - 24, y + 18, c);
}

// kW 表示（1000W 以上は kW、未満は W）
static void fmt_power(char *out, size_t n, double w) {
    double a = fabs(w);
    if (a >= 1000) snprintf(out, n, "%.1f kW", a / 1000.0);
    else snprintf(out, n, "%.0f W", a);
}

static void local_now(int *hh, int *mm, int *ss, int *mon, int *day, int *wday) {
    u64 t = 0;
    TimeCalendarTime ct = {0};
    TimeCalendarAdditionalInfo ai = {0};
    if (R_SUCCEEDED(timeGetCurrentTime(TimeType_UserSystemClock, &t)) &&
        R_SUCCEEDED(timeToCalendarTimeWithMyRule(t, &ct, &ai))) {
        *hh = ct.hour; *mm = ct.minute; *ss = ct.second; *mon = ct.month; *day = ct.day; *wday = ai.wday;
    } else {
        time_t now = time(NULL) + 9 * 3600;   // 取れなければ日本時間で
        struct tm *tm = gmtime(&now);
        *hh = tm->tm_hour; *mm = tm->tm_min; *ss = tm->tm_sec; *mon = tm->tm_mon + 1; *day = tm->tm_mday; *wday = tm->tm_wday;
    }
}

// ------------------------------------------------------------------ 画面
static int g_page = 0;
#define NPAGES 3
static const char *PAGE_NAMES[NPAGES] = {"電気", "グラフ", "部屋"};

static void draw_header(json_t *d) {
    int hh, mm, ss, mon, day, wday;
    local_now(&hh, &mm, &ss, &mon, &day, &wday);
    static const char *WD[7] = {"日", "月", "火", "水", "木", "金", "土"};
    text(F28, C_TEXT, 40, 22, AL, "おうちモニター");
    // ページの見出し
    int x = 300;
    for (int i = 0; i < NPAGES; i++) {
        Col c = i == g_page ? C_TEXT : C_MUTE;
        if (i == g_page) rrect(x - 12, 18, 120, 44, 12, C_CARD);
        text(F28, c, x + 48, 22, AC, "%s", PAGE_NAMES[i]);
        x += 120;
    }
    text(F22, C_MUTE, 300 + 120 * NPAGES + 4, 30, AL, "L/R 切替   Y 読み直し   ＋ 終了");
    text(F48, C_TEXT, W - 40, 10, AR, "%d:%02d", hh, mm);
    text(F22, C_MUTE, W - 170, 30, AR, "%d/%d(%s)", mon, day, WD[wday % 7]);

    // 状態の行
    char st[256] = "";
    Col sc = C_MUTE;
    if (g_err[0]) {
        sc = C_WARN;
        if (g_have_ok) snprintf(st, sizeof st, "%s（%u 秒前の値を表示中）", g_err, (SDL_GetTicks() - g_last_ok) / 1000);
        else snprintf(st, sizeof st, "%s", g_err);
    } else if (!g_have_ok) {
        snprintf(st, sizeof st, "%s:%d から読み込み中…", g_host, g_port);
    }
    if (st[0]) text(F22, sc, 40, 74, AL, "%s", st);
    // 気象警報
    json_t *w = d ? json_object_get(d, "warnings") : NULL;
    if (w && json_is_array(w) && json_array_size(w)) {
        char s[256] = "";
        size_t i; json_t *v;
        json_array_foreach(w, i, v) {
            if (json_is_string(v) && strlen(s) < 180) { if (s[0]) strcat(s, "・"); strcat(s, json_string_value(v)); }
        }
        if (s[0]) text(F22, C_WARN, W - 40, 74, AR, "警報: %s", s);
    }
}

static void card(int x, int y, int w, int h) { rrect(x, y, w, h, 18, C_CARD); }

static void draw_main(json_t *d) {
    double solar = 0, home = 0, grid = 0, batt = 0, soc = -1;
    int has_solar = jnum(d, "power.solar_w", &solar);
    int has_home = jnum(d, "power.home_w", &home);
    int has_grid = jnum(d, "power.grid_w", &grid);
    int has_batt = jnum(d, "power.batt_w", &batt);
    jnum(d, "power.soc", &soc);
    char s[64];

    const int y0 = 110, ch = 290, cw = 350;
    // 太陽光
    card(40, y0, cw, ch);
    text(F28, C_SOLAR, 70, y0 + 20, AL, "太陽光");
    if (has_solar) {
        fmt_power(s, sizeof s, solar);
        text(F72, C_TEXT, 40 + cw / 2, y0 + 90, AC, "%s", s);
        if (g_panel_kw > 0) {
            double pct = solar / (g_panel_kw * 10.0);
            text(F22, C_MUTE, 40 + cw / 2, y0 + 200, AC, "パネル %.2fkW の %.0f%%", g_panel_kw, pct);
            fill(70, y0 + 240, cw - 60, 12, C_LINE);
            fill(70, y0 + 240, (int)((cw - 60) * fmin(1.0, fmax(0.0, pct / 100.0))), 12, C_SOLAR);
        }
    } else text(F72, C_MUTE, 40 + cw / 2, y0 + 90, AC, "—");

    // 蓄電池
    int bx = 465;
    card(bx, y0, cw, ch);
    text(F28, C_BATT, bx + 30, y0 + 20, AL, "蓄電池");
    if (soc >= 0) {
        char num[16]; int nw = 0, pw = 0, th = 0;
        snprintf(num, sizeof num, "%.0f", soc);
        TTF_SizeUTF8(F120, num, &nw, &th);
        TTF_SizeUTF8(F48, "%", &pw, &th);
        int nx = bx + (cw - nw - pw - 6) / 2;
        text(F120, C_TEXT, nx, y0 + 50, AL, "%s", num);
        text(F48, C_MUTE, nx + nw + 6, y0 + 112, AL, "%%");
        fill(bx + 30, y0 + 200, cw - 60, 18, C_LINE);
        Col bc = soc < 20 ? C_WARN : C_BATT;
        fill(bx + 30, y0 + 200, (int)((cw - 60) * fmin(1.0, soc / 100.0)), 18, bc);
    } else text(F72, C_MUTE, bx + cw / 2, y0 + 90, AC, "—");
    if (has_batt) {
        fmt_power(s, sizeof s, batt);
        if (batt > 20) text(F28, C_BATT, bx + cw / 2, y0 + 236, AC, "充電中 %s", s);
        else if (batt < -20) text(F28, C_HOME, bx + cw / 2, y0 + 236, AC, "放電中 %s", s);
        else text(F28, C_MUTE, bx + cw / 2, y0 + 236, AC, "待機");
    }

    // 家
    int hx = 890;
    card(hx, y0, cw, ch);
    text(F28, C_HOME, hx + 30, y0 + 20, AL, "家で使用中");
    if (has_home) {
        fmt_power(s, sizeof s, home);
        text(F72, C_TEXT, hx + cw / 2, y0 + 90, AC, "%s", s);
    } else text(F72, C_MUTE, hx + cw / 2, y0 + 90, AC, "—");
    const char *bs = jstr(d, "power.batt_state");
    if (bs) text(F22, C_MUTE, hx + cw / 2, y0 + 200, AC, "%s", bs);

    // 流れの矢印（太陽光→蓄電池、蓄電池→家）
    Col off = C_LINE;
    arrow_right(40 + cw + 8, y0 + ch / 2, 465 - 40 - cw - 16, (has_solar && solar > 30) ? C_SOLAR : off);
    arrow_right(bx + cw + 8, y0 + ch / 2, hx - bx - cw - 16, (has_batt && batt < -20) ? C_BATT : ((has_solar && solar > 30) ? C_SOLAR : off));

    // 電力会社（売電・買電）
    const int y1 = 430, h1 = 250;
    card(40, y1, 580, h1);
    text(F28, C_GRID, 70, y1 + 20, AL, "電力会社");
    if (has_grid) {
        fmt_power(s, sizeof s, grid);
        if (grid < -5) text(F72, C_SELL, 70, y1 + 70, AL, "売電 %s", s);
        else if (grid > 5) text(F72, C_BUY, 70, y1 + 70, AL, "買電 %s", s);
        else text(F72, C_MUTE, 70, y1 + 70, AL, "やりとりなし");
    } else text(F72, C_MUTE, 70, y1 + 70, AL, "—");
    double yh, bp, sp;
    if (jnum(d, "money.yen_h", &yh)) {
        Col c = yh >= 0 ? C_SELL : C_BUY;
        text(F36, c, 70, y1 + 170, AL, "%+.0f 円/時", yh);
    }
    const char *band = jstr(d, "money.band");
    if (jnum(d, "money.buy_price", &bp)) {
        int has_sp = jnum(d, "money.sell_price", &sp);
        text(F22, C_MUTE, 590, y1 + 182, AR, "%s 買 %.1f円%s", band ? band : "", bp, "");
        if (has_sp) text(F22, C_MUTE, 590, y1 + 150, AR, "売 %.0f円/kWh", sp);
    }

    // 今日の収支
    int tx = 660;
    card(tx, y1, 580, h1);
    text(F28, C_TEXT, tx + 30, y1 + 20, AL, "今日の収支");
    double net, sy, by, sk, bk;
    if (jnum(d, "money.today.net", &net)) {
        Col c = net >= 0 ? C_SELL : C_BUY;
        text(F72, c, tx + 30, y1 + 70, AL, "%s%.0f 円", net >= 0 ? "+" : "-", fabs(net));
    } else text(F72, C_MUTE, tx + 30, y1 + 70, AL, "—");
    if (jnum(d, "money.today.sell_yen", &sy) && jnum(d, "money.today.sell_kwh", &sk))
        text(F28, C_SELL, tx + 30, y1 + 168, AL, "売電 %.0f円（%.1fkWh）", sy, sk);
    if (jnum(d, "money.today.buy_yen", &by) && jnum(d, "money.today.buy_kwh", &bk))
        text(F28, C_BUY, tx + 30, y1 + 206, AL, "買電 %.0f円（%.1fkWh）", by, bk);
    double gen, use;
    int hg = jnum(d, "today.gen_kwh", &gen), hu = jnum(d, "today.use_kwh", &use);
    if (hg) text(F22, C_MUTE, tx + 550, y1 + 174, AR, "発電 %.1fkWh", gen);
    if (hu) text(F22, C_MUTE, tx + 550, y1 + 210, AR, "使用 %.1fkWh", use);
}

// 24 時間グラフ
static void series_line(json_t *arr, long start, int gx, int gy, int gw, int gh, double ymin, double ymax, Col c) {
    if (!arr || !json_is_array(arr)) return;
    setc(c);
    int px = -1, py = 0;
    long prev_t = 0;
    size_t i; json_t *p;
    json_array_foreach(arr, i, p) {
        if (!json_is_array(p) || json_array_size(p) < 2) continue;
        long t = (long)json_number_value(json_array_get(p, 0));
        double v = json_number_value(json_array_get(p, 1));
        int x = gx + (int)((double)(t - start) / (24.0 * 3600) * gw);
        int y = gy + gh - (int)((v - ymin) / (ymax - ymin) * gh);
        if (px >= 0 && t - prev_t <= 1800) {
            for (int k = -1; k <= 1; k++) SDL_RenderDrawLine(R, px + OX, py + k + OY, x + OX, y + k + OY);
        }
        px = x; py = y; prev_t = t;
    }
}

static void series_range(json_t *arr, double *mn, double *mx) {
    if (!arr || !json_is_array(arr)) return;
    size_t i; json_t *p;
    json_array_foreach(arr, i, p) {
        if (!json_is_array(p) || json_array_size(p) < 2) continue;
        double v = json_number_value(json_array_get(p, 1));
        if (v < *mn) *mn = v;
        if (v > *mx) *mx = v;
    }
}

static void draw_graph(json_t *d) {
    json_t *se = json_object_get(d, "series");
    double st = 0;
    if (!se || !jnum(se, "start", &st)) { text(F36, C_MUTE, W / 2, 360, AC, "グラフのデータがありません"); return; }
    long start = (long)st;
    const char *keys[4] = {"solar", "home", "grid", "batt"};
    const char *names[4] = {"太陽光", "家の使用", "買電(+)/売電(−)", "蓄電池 充電(+)/放電(−)"};
    Col cols[4] = {C_SOLAR, C_HOME, C_GRID, C_BATT};
    double mn = 0, mx = 1000;
    for (int k = 0; k < 4; k++) series_range(json_object_get(se, keys[k]), &mn, &mx);
    double step = 1000;
    mx = ceil(mx / step) * step;
    mn = floor(mn / step) * step;
    int gx = 120, gy = 150, gw = 1110, gh = 470;
    card(40, 110, 1200, 590);
    // 目盛り
    for (double v = mn; v <= mx + 1; v += step) {
        int y = gy + gh - (int)((v - mn) / (mx - mn) * gh);
        fill(gx, y, gw, v == 0 ? 2 : 1, v == 0 ? C_MUTE : C_LINE);
        text(F22, C_MUTE, gx - 12, y - 14, AR, "%.0fkW", v / 1000);
    }
    for (int hh = 0; hh <= 24; hh += 3) {
        long t = start + hh * 3600;
        int x = gx + (int)((double)(t - start) / (24.0 * 3600) * gw);
        fill(x, gy, 1, gh, C_LINE);
        long jst = (t + 9 * 3600) % 86400;
        text(F22, C_MUTE, x, gy + gh + 8, AC, "%ld時", jst / 3600);
    }
    for (int k = 0; k < 4; k++) series_line(json_object_get(se, keys[k]), start, gx, gy, gw, gh, mn, mx, cols[k]);
    int lx = gx;
    for (int k = 0; k < 4; k++) {
        fill(lx, 128, 26, 8, cols[k]);
        lx += 34 + text(F22, C_TEXT, lx + 34, 116, AL, "%s", names[k]) + 30;
    }
    text(F22, C_MUTE, W - 60, 116, AR, "過去24時間・10分平均");
}

static void draw_rooms(json_t *d) {
    char s[128];
    // 部屋の温度（SwitchBot + Remo）
    card(40, 110, 580, 590);
    text(F28, C_TEXT, 70, 130, AL, "部屋の温度・湿度");
    int y = 190;
    json_t *lists[2] = {jp(d, "switchbot.rooms"), json_object_get(d, "remo_rooms")};
    for (int l = 0; l < 2; l++) {
        json_t *arr = lists[l];
        if (!arr || !json_is_array(arr)) continue;
        size_t i; json_t *r;
        json_array_foreach(arr, i, r) {
            if (y > 650) break;
            double t, h;
            int ht = jnum(r, "temp_c", &t), hh = jnum(r, "humidity", &h);
            if (!ht) continue;
            const char *name = jstr(r, "room");
            if (!name) name = jstr(r, "name");
            text(F28, C_TEXT, 70, y, AL, "%s", name ? name : "?");
            text(F36, C_TEXT, 470, y - 6, AR, "%.1f℃", t);
            if (hh) text(F28, C_MUTE, 590, y, AR, "%.0f%%", h);
            y += 50;
        }
    }
    if (y == 190) text(F28, C_MUTE, 70, y, AL, "データなし");

    // エアコン
    card(660, 110, 580, 300);
    text(F28, C_TEXT, 690, 130, AL, "エアコン");
    y = 180;
    json_t *ac = json_object_get(d, "aircons");
    if (ac && json_is_array(ac) && json_array_size(ac)) {
        size_t i; json_t *a;
        json_array_foreach(ac, i, a) {
            if (y > 360) break;
            json_t *on = json_object_get(a, "on");
            const char *room = jstr(a, "room");
            const char *mode = jstr(a, "mode");
            double sc, rc, oc, pw;
            int on_ = on && json_is_true(on);
            text(F28, C_TEXT, 690, y, AL, "%s", room ? room : "リビング");
            text(F28, on_ ? C_SELL : C_MUTE, 1210, y, AR, "%s%s%s", on_ ? "運転中" : (on && json_is_false(on) ? "停止" : "?"),
                 on_ && mode ? "・" : "", on_ && mode ? mode : "");
            s[0] = 0;
            int n = 0;
            if (jnum(a, "set_c", &sc)) n += snprintf(s + n, sizeof s - n, "設定 %.0f℃  ", sc);
            if (jnum(a, "room_c", &rc)) n += snprintf(s + n, sizeof s - n, "室温 %.0f℃  ", rc);
            if (jnum(a, "out_c", &oc)) n += snprintf(s + n, sizeof s - n, "外 %.0f℃  ", oc);
            if (jnum(a, "power_w", &pw)) n += snprintf(s + n, sizeof s - n, "%.0fW", pw);
            text(F22, C_MUTE, 690, y + 40, AL, "%s", s);
            y += 90;
        }
    } else text(F28, C_MUTE, 690, y, AL, "データなし");

    // 玄関の鍵（表示のみ）とプラグ
    card(660, 430, 580, 270);
    text(F28, C_TEXT, 690, 450, AL, "玄関・プラグ");
    y = 500;
    json_t *locks = jp(d, "switchbot.locks");
    if (locks && json_is_array(locks)) {
        size_t i; json_t *l;
        json_array_foreach(locks, i, l) {
            if (y > 650) break;
            const char *name = jstr(l, "name");
            const char *stt = jstr(l, "state");
            const char *door = jstr(l, "door");
            if (!stt) continue;
            int locked = !strcmp(stt, "locked");
            text(F28, C_TEXT, 690, y, AL, "%s", name ? name : "鍵");
            (void)door;   // ドアの開閉は出さない（センサーが誤って「開」になることがあるため）
            text(F28, locked ? C_SELL : C_WARN, 1210, y, AR, "%s", locked ? "施錠" : (!strcmp(stt, "unlocked") ? "解錠" : stt));
            y += 44;
        }
    }
    json_t *plugs = json_object_get(d, "plugs");
    if (plugs && json_is_array(plugs)) {
        size_t i; json_t *p;
        json_array_foreach(plugs, i, p) {
            if (y > 650) break;
            const char *name = jstr(p, "label");
            if (!name) name = jstr(p, "name");
            double pw;
            text(F28, C_TEXT, 690, y, AL, "%s", name ? name : "プラグ");
            if (jnum(p, "power_w", &pw)) text(F28, C_TEXT, 1210, y, AR, "%.0f W", pw);
            y += 44;
        }
    }
    if (y == 500) text(F28, C_MUTE, 690, y, AL, "データなし");
}

static void draw_all(void) {
    setc(C_BG);
    SDL_RenderClear(R);
    pthread_mutex_lock(&g_lock);
    json_t *d = g_data;
    draw_header(d);
    if (d) {
        if (g_page == 0) draw_main(d);
        else if (g_page == 1) draw_graph(d);
        else draw_rooms(d);
    } else {
        text(F36, C_MUTE, W / 2, 330, AC, "Mac の電力画面から読み込み中…");
        text(F22, C_MUTE, W / 2, 390, AC, "つながらないときは %s の host= を確認してください", CONFIG_PATH);
    }
    pthread_mutex_unlock(&g_lock);
    SDL_RenderPresent(R);
}

// ------------------------------------------------------------------ main
static TTF_Font *open_font(PlFontData *fd, int size) {
    SDL_RWops *rw = SDL_RWFromConstMem(fd->address, fd->size);
    return TTF_OpenFontRW(rw, 1, size);
}

int main(int argc, char **argv) {
    (void)argc; (void)argv;
    socketInitializeDefault();
    plInitialize(PlServiceType_User);
    load_config();

    // テレビにつなぎっぱなしでも画面が暗くならないようにする
    appletSetMediaPlaybackState(true);
    appletSetIdleTimeDetectionExtension(AppletIdleTimeDetectionExtension_ExtendedUnsafe);

    SDL_Init(SDL_INIT_VIDEO);
    TTF_Init();
    SDL_Window *win = SDL_CreateWindow("ouchi-monitor", 0, 0, W, H, 0);
    R = SDL_CreateRenderer(win, -1, SDL_RENDERER_ACCELERATED | SDL_RENDERER_PRESENTVSYNC);
    SDL_SetRenderDrawBlendMode(R, SDL_BLENDMODE_BLEND);

    PlFontData fd, fdx;
    plGetSharedFontByType(&fd, PlSharedFontType_Standard);
    (void)fdx;
    F22 = open_font(&fd, 22); F28 = open_font(&fd, 28); F36 = open_font(&fd, 36);
    F48 = open_font(&fd, 48); F72 = open_font(&fd, 72); F120 = open_font(&fd, 120);

    padConfigureInput(1, HidNpadStyleSet_NpadStandard);
    PadState pad;
    padInitializeDefault(&pad);

    pthread_t th;
    pthread_create(&th, NULL, fetch_thread, NULL);

    int last_sec = -1;
    while (appletMainLoop()) {
        padUpdate(&pad);
        u64 down = padGetButtonsDown(&pad);
        if (down & HidNpadButton_Plus) break;
        if (down & (HidNpadButton_R | HidNpadButton_ZR | HidNpadButton_AnyRight)) { g_page = (g_page + 1) % NPAGES; g_dirty = 1; }
        if (down & (HidNpadButton_L | HidNpadButton_ZL | HidNpadButton_AnyLeft)) { g_page = (g_page + NPAGES - 1) % NPAGES; g_dirty = 1; }
        if (down & HidNpadButton_Y) { g_force = 1; }

        int hh, mm, ss, mon, day, wday;
        local_now(&hh, &mm, &ss, &mon, &day, &wday);
        if (ss != last_sec) {
            last_sec = ss;
            g_dirty = 1;
            // 焼き付き防止: 1 分ごとに全体を数ピクセルずらす
            static const int sx[5] = {0, 3, 6, 3, 0}, sy[5] = {0, 2, 4, 6, 3};
            OX = sx[mm % 5] - 3; OY = sy[(mm / 5) % 5] - 3;
        }
        if (g_dirty) { g_dirty = 0; draw_all(); }
        else SDL_Delay(16);
    }

    g_running = 0;
    pthread_join(th, NULL);
    appletSetMediaPlaybackState(false);
    if (g_data) json_decref(g_data);
    TTF_Quit();
    SDL_DestroyRenderer(R);
    SDL_DestroyWindow(win);
    SDL_Quit();
    plExit();
    socketExit();
    return 0;
}
