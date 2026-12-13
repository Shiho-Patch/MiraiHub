package io.github.xiaofan6ya.workbuddy2api;

import android.content.Context;
import android.graphics.*;
import android.view.View;

/** Local vector artwork matching the web login's silver/graphite orbital system. */
final class BootArtwork extends View {
    private final Paint paint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final boolean planet;
    private boolean dark;

    BootArtwork(Context context, boolean planet) {
        super(context);
        this.planet = planet;
        setImportantForAccessibility(IMPORTANT_FOR_ACCESSIBILITY_NO);
    }

    void setDark(boolean dark) { this.dark = dark; invalidate(); }

    private void stroke(Canvas canvas, RectF bounds, int color, float width) {
        paint.setShader(null); paint.setStyle(Paint.Style.STROKE);
        paint.setColor(color); paint.setStrokeWidth(width);
        canvas.drawOval(bounds, paint);
    }

    @Override protected void onDraw(Canvas canvas) {
        super.onDraw(canvas);
        int save = canvas.save();
        float scale = Math.min(getWidth() / (planet ? 580f : 40f), getHeight() / (planet ? 300f : 40f));
        canvas.translate((getWidth() - (planet ? 580 : 40) * scale) / 2,
                (getHeight() - (planet ? 300 : 40) * scale) / 2);
        canvas.scale(scale, scale);
        int accent = Color.parseColor(dark ? "#c6d6e5" : "#607d95");
        if (!planet) {
            paint.setStyle(Paint.Style.FILL); paint.setColor(Color.parseColor(dark ? "#192028" : "#edf1f4"));
            canvas.drawRoundRect(new RectF(1, 1, 39, 39), 12, 12, paint);
            paint.setStyle(Paint.Style.STROKE); paint.setStrokeWidth(1);
            paint.setColor(Color.parseColor(dark ? "#465667" : "#bdc9d3"));
            canvas.drawRoundRect(new RectF(1, 1, 39, 39), 12, 12, paint);
            paint.setColor(Color.parseColor(dark ? "#edf2f7" : "#202a34"));
            paint.setStrokeWidth(2.7f); paint.setStrokeCap(Paint.Cap.ROUND); paint.setStrokeJoin(Paint.Join.ROUND);
            Path mark = new Path(); mark.moveTo(10.5f, 28); mark.lineTo(10.5f, 12.5f);
            mark.lineTo(20, 21.5f); mark.lineTo(29.5f, 12.5f); mark.lineTo(29.5f, 28);
            canvas.drawPath(mark, paint);
            paint.setStyle(Paint.Style.FILL); paint.setColor(accent); canvas.drawCircle(30.4f, 10.2f, 1.8f, paint);
        } else {
            paint.setStyle(Paint.Style.FILL); paint.setColor(accent);
            for (int i = 0; i < 26; i++) {
                paint.setAlpha(i % 3 == 0 ? 150 : 75);
                canvas.drawCircle(28 + (i * 137 + 41) % 524, 12 + (i * i * 29 + 13) % 276, i % 7 == 0 ? 1.6f : .8f, paint);
            }
            paint.setAlpha(255);
            int orbitSave = canvas.save(); canvas.rotate(-23, 290, 155);
            stroke(canvas, new RectF(69, 78, 511, 232), (accent & 0x00ffffff) | 0x30000000, 1);
            stroke(canvas, new RectF(106, 99, 474, 211), (accent & 0x00ffffff) | 0x70000000, 1);
            stroke(canvas, new RectF(134, 115, 446, 195), (accent & 0x00ffffff) | 0x40000000, 9);
            canvas.restoreToCount(orbitSave);
            paint.setStyle(Paint.Style.FILL);
            paint.setShader(new RadialGradient(266, 120, 130, new int[]{
                Color.parseColor(dark ? "#eff4f8" : "#e8eef2"),
                Color.parseColor(dark ? "#9fadb9" : "#9eafbd"),
                Color.parseColor(dark ? "#455667" : "#657e91"),
                Color.parseColor(dark ? "#1d2937" : "#384f62")},
                new float[]{0, .42f, .8f, 1}, Shader.TileMode.CLAMP));
            canvas.drawCircle(290, 145, 72, paint); paint.setShader(null);
            int clipSave = canvas.save(); Path clip = new Path(); clip.addCircle(290, 145, 72, Path.Direction.CW);
            canvas.clipPath(clip); canvas.rotate(-18, 290, 145);
            paint.setColor((accent & 0x00ffffff) | 0x30000000);
            paint.setStyle(Paint.Style.STROKE); paint.setStrokeWidth(1);
            for (int y = 104; y < 208; y += 15) {
                Path band = new Path(); band.moveTo(205, y); band.quadTo(290, y - 30, 378, y + 4); canvas.drawPath(band, paint);
            }
            canvas.restoreToCount(clipSave);
            canvas.save(); canvas.rotate(-23, 290, 155);
            paint.setColor((accent & 0x00ffffff) | 0x88000000); paint.setStrokeWidth(9);
            canvas.drawArc(new RectF(134, 115, 446, 195), 0, 180, false, paint); canvas.restore();
            paint.setStyle(Paint.Style.FILL); paint.setColor(accent); canvas.drawCircle(290, 39, 4, paint);
            stroke(canvas, new RectF(280, 29, 300, 49), (accent & 0x00ffffff) | 0x33000000, 1);
        }
        canvas.restoreToCount(save);
    }
}
