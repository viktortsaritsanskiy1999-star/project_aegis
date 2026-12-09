package com.hai.aegis.wear.ui

import android.animation.ValueAnimator
import android.content.Context
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.graphics.RadialGradient
import android.graphics.RectF
import android.graphics.Shader
import android.util.AttributeSet
import android.util.TypedValue
import android.view.View
import android.view.animation.DecelerateInterpolator
import android.view.animation.LinearInterpolator
import kotlin.math.min

/**
 * Lightweight OLED ambient ring & top-arc glow backdrop for the AEGIS Wear OS Companion APK.
 *
 * Power & lifecycle guarantees:
 * - Pure black `#000000` OLED canvas.
 * - Breathing animation (opacity 0.55..0.85, 3.8 s full cycle) and 380 ms telemetry ACK pulse
 *   run ONLY while [animationsEnabled] is true (Activity RESUMED & visible) and are stopped
 *   immediately on pause/stop/detach.
 */
class AegisWearRingView @JvmOverloads constructor(
    context: Context,
    attrs: AttributeSet? = null,
    defStyleAttr: Int = 0,
) : View(context, attrs, defStyleAttr) {

    enum class Mode {
        MONITORING_ACTIVE,
        WORKOUT_MONITORING,
        STATUS_WARNING,
        WORKOUT_ALERT,
    }

    private val ringInsetPx = dp(7f) // Spec: 6-8 dp
    private val ringStrokePx = dp(2.75f) // Spec: 2.5-3 dp
    private val glowHaloStrokePx = dp(8f)

    private val ringBounds = RectF()
    private var topGlowShader: RadialGradient? = null
    private var lastShaderW = 0
    private var lastShaderH = 0
    private var lastShaderMode: Mode? = null

    private var mode: Mode = Mode.STATUS_WARNING
    private var animationsEnabled: Boolean = false
    private var breathOpacity: Float = 0.70f
    private var telemetryPulseStrength: Float = 0f

    private var breathAnimator: ValueAnimator? = null
    private var pulseAnimator: ValueAnimator? = null

    private val cyanGlowPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
        strokeWidth = glowHaloStrokePx
        color = COLOR_CYAN
        strokeCap = Paint.Cap.ROUND
    }

    private val cyanRingPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
        strokeWidth = ringStrokePx
        color = COLOR_CYAN
        strokeCap = Paint.Cap.ROUND
    }

    private val amberSegmentPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
        strokeWidth = ringStrokePx
        color = COLOR_AMBER
        strokeCap = Paint.Cap.ROUND
    }

    private val amberAlertArcPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
        strokeWidth = dp(2.5f)
        color = COLOR_AMBER
        strokeCap = Paint.Cap.ROUND
    }

    private val topGlowPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.FILL
    }

    fun setMode(newMode: Mode) {
        if (mode == newMode) return
        mode = newMode
        lastShaderMode = null
        syncAnimators()
        invalidate()
    }

    fun setAnimationsEnabled(enabled: Boolean) {
        if (animationsEnabled == enabled) return
        animationsEnabled = enabled
        syncAnimators()
    }

    /**
     * Triggers the approved 350 ms cyan glow boost upon local telemetry batch send/ACK.
     */
    fun triggerTelemetryPulse() {
        if (!animationsEnabled || mode != Mode.MONITORING_ACTIVE) return
        pulseAnimator?.cancel()
        pulseAnimator = ValueAnimator.ofFloat(1f, 0f).apply {
            duration = TELEMETRY_PULSE_MS
            interpolator = DecelerateInterpolator()
            addUpdateListener { anim ->
                telemetryPulseStrength = anim.animatedValue as Float
                invalidate()
            }
            start()
        }
    }

    /**
     * Triggers the approved subtle 250 ms cyan glow flash (0.75 -> 1.0 -> 0.75) upon live HR update
     * during active Workout Monitoring (WEAR_OS_WORKOUT_MONITORING_FINAL §1).
     */
    fun triggerWorkoutHrPulse() {
        if (!animationsEnabled || mode != Mode.WORKOUT_MONITORING) return
        pulseAnimator?.cancel()
        pulseAnimator = ValueAnimator.ofFloat(1f, 0f).apply {
            duration = WORKOUT_HR_PULSE_MS
            interpolator = DecelerateInterpolator()
            addUpdateListener { anim ->
                telemetryPulseStrength = anim.animatedValue as Float
                invalidate()
            }
            start()
        }
    }

    private fun syncAnimators() {
        if (animationsEnabled && mode == Mode.MONITORING_ACTIVE) {
            if (breathAnimator == null) {
                breathAnimator = ValueAnimator.ofFloat(BREATH_MIN_ALPHA, BREATH_MAX_ALPHA).apply {
                    duration = BREATH_HALF_CYCLE_MS
                    repeatMode = ValueAnimator.REVERSE
                    repeatCount = ValueAnimator.INFINITE
                    interpolator = LinearInterpolator()
                    addUpdateListener { anim ->
                        breathOpacity = anim.animatedValue as Float
                        invalidate()
                    }
                    start()
                }
            } else if (breathAnimator?.isRunning != true) {
                breathAnimator?.start()
            }
        } else {
            breathAnimator?.cancel()
            breathAnimator = null
            if (!animationsEnabled || mode != Mode.WORKOUT_MONITORING) {
                pulseAnimator?.cancel()
                pulseAnimator = null
                telemetryPulseStrength = 0f
            }
            breathOpacity = if (mode == Mode.WORKOUT_MONITORING) WORKOUT_BASE_ALPHA else 0.70f
        }
    }

    override fun onDetachedFromWindow() {
        breathAnimator?.cancel()
        breathAnimator = null
        pulseAnimator?.cancel()
        pulseAnimator = null
        telemetryPulseStrength = 0f
        super.onDetachedFromWindow()
    }

    override fun onSizeChanged(w: Int, h: Int, oldw: Int, oldh: Int) {
        super.onSizeChanged(w, h, oldw, oldh)
        val size = min(w, h).toFloat()
        val left = (w - size) / 2f + ringInsetPx
        val top = (h - size) / 2f + ringInsetPx
        ringBounds.set(left, top, left + size - ringInsetPx * 2f, top + size - ringInsetPx * 2f)
        lastShaderMode = null
    }

    override fun onDraw(canvas: Canvas) {
        super.onDraw(canvas)
        canvas.drawColor(Color.BLACK)
        if (width <= 0 || height <= 0) return

        when (mode) {
            Mode.MONITORING_ACTIVE -> drawMonitoringRing(canvas, baseOpacity = breathOpacity)
            Mode.WORKOUT_MONITORING -> drawMonitoringRing(canvas, baseOpacity = WORKOUT_BASE_ALPHA)
            Mode.STATUS_WARNING -> drawSegmentedAmberStatus(canvas)
            Mode.WORKOUT_ALERT -> drawWorkoutAlertGlow(canvas)
        }
    }

    private fun drawMonitoringRing(canvas: Canvas, baseOpacity: Float) {
        val effectiveOpacity = (baseOpacity + telemetryPulseStrength * (1f - baseOpacity))
            .coerceIn(0f, 1f)
        val haloAlpha = ((0.14f + 0.24f * telemetryPulseStrength) * effectiveOpacity * 255f)
            .toInt()
            .coerceIn(0, 255)
        val ringAlpha = (effectiveOpacity * 255f).toInt().coerceIn(0, 255)

        cyanGlowPaint.alpha = haloAlpha
        canvas.drawOval(ringBounds, cyanGlowPaint)

        cyanRingPaint.alpha = ringAlpha
        canvas.drawOval(ringBounds, cyanRingPaint)
    }

    private fun drawSegmentedAmberStatus(canvas: Canvas) {
        ensureTopGlowShader(
            centerAlpha = 52, // Soft amber glow along top
            radiusFactor = 0.52f,
        )
        topGlowPaint.shader = topGlowShader
        canvas.drawRect(0f, 0f, width.toFloat(), height * 0.55f, topGlowPaint)

        // 6 evenly spaced amber arcs, opacity 0.40 (spec: 4-6 segments, 0.35-0.45 opacity)
        amberSegmentPaint.alpha = (0.40f * 255f).toInt()
        val segmentCount = 6
        val stepDeg = 360f / segmentCount
        val gapDeg = 14f
        val sweepDeg = stepDeg - gapDeg
        for (i in 0 until segmentCount) {
            val startDeg = -90f + i * stepDeg + gapDeg / 2f
            canvas.drawArc(ringBounds, startDeg, sweepDeg, false, amberSegmentPaint)
        }
    }

    private fun drawWorkoutAlertGlow(canvas: Canvas) {
        ensureTopGlowShader(
            centerAlpha = 98, // Distinct top-arc amber glow for Live Telemetry Alert
            radiusFactor = 0.58f,
        )
        topGlowPaint.shader = topGlowShader
        canvas.drawRect(0f, 0f, width.toFloat(), height * 0.60f, topGlowPaint)

        // Subtle outer halo along top arc
        amberSegmentPaint.alpha = (0.28f * 255f).toInt()
        amberSegmentPaint.strokeWidth = dp(7f)
        canvas.drawArc(ringBounds, -148f, 116f, false, amberSegmentPaint)
        amberSegmentPaint.strokeWidth = ringStrokePx

        // Crisp top amber accent arc
        amberAlertArcPaint.alpha = (0.92f * 255f).toInt()
        canvas.drawArc(ringBounds, -145f, 110f, false, amberAlertArcPaint)
    }

    private fun ensureTopGlowShader(centerAlpha: Int, radiusFactor: Float) {
        if (topGlowShader != null &&
            lastShaderW == width &&
            lastShaderH == height &&
            lastShaderMode == mode
        ) {
            return
        }
        val radius = (min(width, height) * radiusFactor).coerceAtLeast(1f)
        val topColor = Color.argb(centerAlpha, 0xF5, 0xA6, 0x23)
        val midColor = Color.argb((centerAlpha * 0.35f).toInt(), 0xF5, 0xA6, 0x23)
        topGlowShader = RadialGradient(
            width / 2f,
            ringInsetPx,
            radius,
            intArrayOf(topColor, midColor, Color.TRANSPARENT),
            floatArrayOf(0f, 0.45f, 1f),
            Shader.TileMode.CLAMP,
        )
        lastShaderW = width
        lastShaderH = height
        lastShaderMode = mode
    }

    private fun dp(value: Float): Float = TypedValue.applyDimension(
        TypedValue.COMPLEX_UNIT_DIP,
        value,
        resources.displayMetrics,
    )

    companion object {
        private const val COLOR_CYAN = 0xFF2CE8F5.toInt()
        private const val COLOR_AMBER = 0xFFF5A623.toInt()
        private const val BREATH_MIN_ALPHA = 0.55f
        private const val BREATH_MAX_ALPHA = 0.85f
        private const val WORKOUT_BASE_ALPHA = 0.75f
        private const val BREATH_HALF_CYCLE_MS = 1900L // 3.8 s full cycle (spec: 3.5-4 s)
        private const val TELEMETRY_PULSE_MS = 350L // Spec: 350 ms
        private const val WORKOUT_HR_PULSE_MS = 250L // Spec: 250 ms
    }
}
