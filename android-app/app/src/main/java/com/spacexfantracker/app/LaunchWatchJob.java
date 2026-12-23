package com.spacexfantracker.app;

import android.app.job.JobInfo;
import android.app.job.JobParameters;
import android.app.job.JobScheduler;
import android.app.job.JobService;
import android.content.ComponentName;
import android.content.Context;

import org.json.JSONArray;
import org.json.JSONObject;

/**
 * Every 30 minutes, with the app closed too (the system runs it, and again after a restart): the launches with a
 * reminder are checked for a new time or a hold (LaunchWatch), and the home screen widget gets the next launch
 * (NextLaunchWidget). Nothing to do - no reminders, no widget - means no request at all.
 */
public class LaunchWatchJob extends JobService {
    private static final int JOB_ID = 4417;
    private static final long PERIOD_MS = 30 * 60 * 1000L;

    static void schedule(Context context) {
        JobScheduler js = context.getSystemService(JobScheduler.class);
        if (js == null || js.getPendingJob(JOB_ID) != null) return;
        JobInfo job = new JobInfo.Builder(JOB_ID, new ComponentName(context, LaunchWatchJob.class))
                .setPeriodic(PERIOD_MS)
                .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY)
                .setPersisted(true)
                .build();
        try {
            js.schedule(job);
        } catch (Exception ignored) { }
    }

    @Override
    public boolean onStartJob(JobParameters params) {
        Context context = getApplicationContext();
        new Thread(() -> {
            // one request for both - the site's shared copy, not Launch Library (LaunchWatch.SHARED_UPCOMING_URL)
            boolean widgets = NextLaunchWidget.hasWidgets(context), reminders = !LaunchWatch.isEmpty(context);
            JSONObject data = widgets || reminders ? LaunchWatch.fetchJson(LaunchWatch.SHARED_UPCOMING_URL) : null;
            try {
                if (widgets) refreshNextLaunch(context, data);
            } catch (Exception ignored) { }
            try {
                if (reminders) LaunchWatch.checkAll(context, data);
            } catch (Exception ignored) { }
            jobFinished(params, false);
        }).start();
        return true;
    }

    @Override
    public boolean onStopJob(JobParameters params) {
        return true;
    }

    /** the widgets' next launch from the site's shared copy of Launch Library's (in English - the site's own name kept for the ones it listed) */
    static void refreshNextLaunch(Context context) {
        if (!NextLaunchWidget.hasWidgets(context)) return;
        refreshNextLaunch(context, LaunchWatch.fetchJson(LaunchWatch.SHARED_UPCOMING_URL));
    }

    /** the same with the site's shared copy already asked for (null: no answer) */
    static void refreshNextLaunch(Context context, JSONObject data) {
        if (!NextLaunchWidget.hasWidgets(context)) return;
        JSONArray results = data != null ? data.optJSONArray("results") : null;
        if (results == null) {
            NextLaunchWidget.render(context);   // at least the countdown moves on
            return;
        }
        long now = System.currentTimeMillis();
        long fetchedAt = data.optLong("_fetchedAt", now);
        // An old copy (the worker serves its last one while Launch Library refuses it - on a launch day even hours old)
        // or one older than what the site last said: the launch times in it are out of date - a launch whose time had
        // moved later read as already gone, and the widget jumped to the launch after it. Nothing is changed by it.
        if (now - fetchedAt > LaunchWatch.STALE_MS || fetchedAt < NextLaunchWidget.siteAt(context)) {
            NextLaunchWidget.render(context);
            return;
        }
        // all of them for the upcoming launches widget (the site's names kept for the ones it listed)
        JSONArray list = new JSONArray();
        for (int i = 0; i < results.length(); i++) {
            JSONObject l = results.optJSONObject(i);
            if (l == null) continue;
            try {
                list.put(new JSONObject().put("id", l.optString("id", "")).put("name", l.optString("name", ""))
                        .put("image", l.optString("image", "")).put("t0", LaunchWatch.parseIso(l.optString("net", ""))));
            } catch (org.json.JSONException ignored) { }
        }
        NextLaunchWidget.setLaunchLibraryList(context, list, fetchedAt);
        NextLaunchWidget.listImage(context);
        // If the widget's current launch is reported On Hold / Delayed / Scrubbed in Launch Library (even with
        // net <= now), flip the widget out of fake in-flight mode immediately instead of skipping over it.
        String cur = NextLaunchWidget.currentId(context);
        long curT0 = NextLaunchWidget.currentT0(context);
        if (!cur.isEmpty()) {
            for (int i = 0; i < results.length(); i++) {
                JSONObject l = results.optJSONObject(i);
                if (l == null || !cur.equals(l.optString("id"))) continue;
                JSONObject stObj = l.optJSONObject("status");
                String stText = stObj != null
                        ? (stObj.optString("name", "") + " " + stObj.optString("abbrev", "")).toLowerCase(java.util.Locale.ROOT)
                        : "";
                boolean isHold = stText.contains("hold") || stText.contains("delay") || stText.contains("scrub")
                        || stText.contains("cancel") || stText.contains("abort")
                        || stText.contains("tbd") || stText.contains("tbc");
                long net = LaunchWatch.parseIso(l.optString("net", ""));
                if (isHold) {
                    NextLaunchWidget.setBackgroundHold(context, cur, true);
                    if (net > now && Math.abs(net - curT0) >= 60 * 1000L) {
                        NextLaunchWidget.setNext(context, cur, l.optString("name", ""), net,
                                l.optString("image", ""), null, false);
                    } else {
                        NextLaunchWidget.render(context);
                    }
                    return;
                } else {
                    NextLaunchWidget.setBackgroundHold(context, cur, false);
                }
                break;
            }
        }
        // the widget's launch, while still ahead (or flying): it moves on only when the copy has it later than now - a
        // copy that doesn't (or no longer lists it) and still says T-0 is ahead is wrong about it, so it stays
        if (!cur.isEmpty() && curT0 > now) {
            boolean ahead = false;
            for (int i = 0; i < results.length(); i++) {
                JSONObject l = results.optJSONObject(i);
                if (l != null && cur.equals(l.optString("id")) && LaunchWatch.parseIso(l.optString("net", "")) > now) ahead = true;
            }
            if (!ahead) {
                NextLaunchWidget.render(context);
                return;
            }
        }
        for (int i = 0; i < results.length(); i++) {
            JSONObject l = results.optJSONObject(i);
            if (l == null) continue;
            long net = LaunchWatch.parseIso(l.optString("net", ""));
            if (net <= now) continue;
            NextLaunchWidget.setNext(context, l.optString("id", ""), l.optString("name", ""), net,
                    l.optString("image", ""), null, false);
            return;
        }
        NextLaunchWidget.render(context);
    }
}
