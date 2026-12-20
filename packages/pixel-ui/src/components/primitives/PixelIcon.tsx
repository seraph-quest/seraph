import type { ReactNode } from "react";
import { PixelIconName } from "../../types";

export interface PixelIconProps {
  name: PixelIconName;
  size?: 16 | 20 | 24 | 32;
  label?: string;
  className?: string;
}

export interface SeraphMarkProps {
  size?: number;
  label?: string;
  className?: string;
}

/**
 * Crisp 6-winged geometric Seraph emblem + central icosahedron diamond.
 * Used at small UI scales (top bar wordmark mark, compact HUD, <= 32px slots).
 */
export function SeraphMark({ size = 22, label, className = "" }: SeraphMarkProps) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 36 36"
      fill="currentColor"
      shapeRendering="geometricPrecision"
      className={className}
      aria-hidden={label ? undefined : true}
      aria-label={label}
      role={label ? "img" : undefined}
    >
      {/* Upper wing pair */}
      <polygon points="22.2,14.8 26.2,6.5 30.6,3.2 29.2,9.5 25.6,14.2 23.5,16.0" />
      <polygon points="13.8,14.8 9.8,6.5 5.4,3.2 6.8,9.5 10.4,14.2 12.5,16.0" />
      {/* Middle wing pair */}
      <polygon points="22.8,16.4 30.5,14.2 34.6,15.6 32.4,18.4 27.8,19.8 22.8,19.6" />
      <polygon points="13.2,16.4 5.5,14.2 1.4,15.6 3.6,18.4 8.2,19.8 13.2,19.6" />
      {/* Lower wing pair */}
      <polygon points="22.0,21.0 25.6,23.2 29.4,30.6 26.2,32.0 23.2,27.2 21.0,22.2" />
      <polygon points="14.0,21.0 10.4,23.2 6.6,30.6 9.8,32.0 12.8,27.2 15.0,22.2" />
      {/* Central Platonic diamond core */}
      <polygon points="18,13.2 21.2,18 18,22.8 14.8,18" />
    </svg>
  );
}

const ICON_PATHS: Record<PixelIconName, ReactNode> = {
  [PixelIconName.Sanctum]: (
    <>
      <path d="M2.5 7.2 8 2.8l5.5 4.4V13a1 1 0 0 1-1 1h-9a1 1 0 0 1-1-1z" />
      <path d="M6 14V9.5h4V14" />
    </>
  ),
  [PixelIconName.QuestLog]: (
    <>
      <rect x="3" y="2.25" width="10" height="11.5" rx="1.5" />
      <path d="M5.5 5.5h5M5.5 8h5M5.5 10.5h3.2" />
    </>
  ),
  [PixelIconName.Codex]: (
    <>
      <path d="M8 3.8C6.6 2.9 4.5 2.7 2.5 3.2v9.6c2-.5 4.1-.3 5.5.6 1.4-.9 3.5-1.1 5.5-.6V3.2c-2-.5-4.1-.3-5.5.6z" />
      <path d="M8 3.8v9.6" />
    </>
  ),
  [PixelIconName.Armory]: (
    <>
      <polygon points="8,1.8 13.4,4.9 13.4,11.1 8,14.2 2.6,11.1 2.6,4.9" />
      <circle cx="8" cy="8" r="2.2" />
    </>
  ),
  [PixelIconName.Mic]: (
    <>
      <rect x="5.75" y="2" width="4.5" height="7.5" rx="2.25" />
      <path d="M3.75 7.5a4.25 4.25 0 0 0 8.5 0M8 11.75V14M5.75 14h4.5" />
    </>
  ),
  [PixelIconName.MicOff]: (
    <>
      <rect x="5.75" y="2" width="4.5" height="7.5" rx="2.25" />
      <path d="M3.75 7.5a4.25 4.25 0 0 0 7.1 3.1M8 11.75V14M5.75 14h4.5M2.5 2.5l11 11" />
    </>
  ),
  [PixelIconName.Speaker]: (
    <>
      <path d="M3 6.2h2.4L8.6 3.5v9L5.4 9.8H3z" />
      <path d="M11 6.2a2.5 2.5 0 0 1 0 3.6M12.8 4.4a5 5 0 0 1 0 7.2" />
    </>
  ),
  [PixelIconName.SpeakerOff]: (
    <>
      <path d="M3 6.2h2.4L8.6 3.5v9L5.4 9.8H3z" />
      <path d="M11 6l3 4M14 6l-3 4" />
    </>
  ),
  [PixelIconName.Send]: (
    <>
      <path d="M2.5 8h10.5M9.5 4.5 13.2 8l-3.7 3.5" />
    </>
  ),
  [PixelIconName.Stop]: <rect x="4" y="4" width="8" height="8" rx="1.25" fill="currentColor" stroke="none" />,
  [PixelIconName.Expand]: (
    <>
      <path d="M2.5 6V2.5H6M10 2.5h3.5V6M13.5 10v3.5H10M6 13.5H2.5V10" />
    </>
  ),
  [PixelIconName.Settings]: (
    <>
      <circle cx="8" cy="8" r="2.2" />
      <path d="M8 1.9v1.5M8 12.6v1.5M1.9 8h1.5M12.6 8h1.5M3.7 3.7l1.1 1.1M11.2 11.2l1.1 1.1M12.3 3.7l-1.1 1.1M4.8 11.2l-1.1 1.1" />
      <circle cx="8" cy="8" r="4.4" strokeDasharray="3.2 1.4" />
    </>
  ),
  [PixelIconName.Plug]: (
    <>
      <path d="M6 2.5v3M10 2.5v3M4.25 5.5h7.5v2.2a3.75 3.75 0 0 1-7.5 0zM8 11.45V14" />
    </>
  ),
  [PixelIconName.Spark]: (
    <>
      <path d="M8 2 9.5 6.5 14 8l-4.5 1.5L8 14l-1.5-4.5L2 8l4.5-1.5z" />
    </>
  ),
  [PixelIconName.Shield]: (
    <>
      <path d="M8 2 13 4v4.1c0 3-2.1 5-5 5.9-2.9-.9-5-2.9-5-5.9V4z" />
    </>
  ),
  [PixelIconName.Refresh]: (
    <>
      <path d="M13 8a5 5 0 1 1-1.35-3.42L13 6" />
      <path d="M13 2.5V6H9.5" />
    </>
  ),
  [PixelIconName.Plus]: (
    <>
      <path d="M8 3v10M3 8h10" />
    </>
  ),
  [PixelIconName.Check]: (
    <>
      <path d="M3.2 8.4 6.5 11.7 12.8 4.8" />
    </>
  ),
  [PixelIconName.Close]: (
    <>
      <path d="M3.8 3.8l8.4 8.4M12.2 3.8l-8.4 8.4" />
    </>
  ),
  [PixelIconName.Alert]: (
    <>
      <path d="M8 2.4 13.8 13H2.2z" />
      <path d="M8 6.4v3.1M8 11.2h.01" />
    </>
  ),
  [PixelIconName.Keyboard]: (
    <>
      <rect x="1.8" y="3.8" width="12.4" height="8.4" rx="1.4" />
      <path d="M4.2 6.6h1M7 6.6h1M9.8 6.6h1M4.6 9.6h6.8" />
    </>
  ),
};

export function PixelIcon({
  name,
  size = 16,
  label,
  className = "",
}: PixelIconProps) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.45"
      strokeLinecap="round"
      strokeLinejoin="round"
      shapeRendering="geometricPrecision"
      className={className}
      aria-hidden={label ? undefined : true}
      aria-label={label}
      role={label ? "img" : undefined}
    >
      {ICON_PATHS[name]}
    </svg>
  );
}
