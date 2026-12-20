export interface PixelRmsMeterProps {
  rms: number;
  active?: boolean;
  label?: string;
}

const BAR_HEIGHTS = [4, 6, 8, 10, 12, 13, 14, 14] as const;

export function PixelRmsMeter({
  rms,
  active = false,
  label = "Voice level",
}: PixelRmsMeterProps) {
  const clamped = Number.isFinite(rms) ? Math.min(1, Math.max(0, rms)) : 0;
  const activeCount = active ? Math.max(1, Math.round(clamped * BAR_HEIGHTS.length)) : Math.round(clamped * BAR_HEIGHTS.length);

  return (
    <div
      className="px-rms-meter"
      role="meter"
      aria-label={label}
      aria-valuemin={0}
      aria-valuemax={100}
      aria-valuenow={Math.round(clamped * 100)}
      data-rms={clamped.toFixed(3)}
    >
      {BAR_HEIGHTS.map((height, index) => {
        const lit = index < activeCount;
        const barClass = lit
          ? index >= BAR_HEIGHTS.length - 2
            ? "px-rms-bar px-rms-bar--peak"
            : "px-rms-bar px-rms-bar--active"
          : "px-rms-bar";
        return (
          <span
            key={index}
            className={barClass}
            style={{ height: `${height}px` }}
            data-lit={lit ? "true" : "false"}
          />
        );
      })}
    </div>
  );
}
