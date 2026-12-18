import type { ReactNode } from "react";
import { PixelIconName } from "../../types";

export interface PixelIconProps {
  name: PixelIconName;
  size?: 16 | 32;
  label?: string;
  className?: string;
}

const ICON_PATHS: Record<PixelIconName, ReactNode> = {
  [PixelIconName.Sanctum]: (
    <>
      <rect x="7" y="2" width="2" height="2" />
      <rect x="5" y="4" width="6" height="2" />
      <rect x="3" y="6" width="10" height="8" />
      <rect x="6" y="9" width="4" height="5" fill="var(--px-bg-0)" />
    </>
  ),
  [PixelIconName.QuestLog]: (
    <>
      <rect x="3" y="2" width="10" height="12" />
      <rect x="5" y="4" width="6" height="2" fill="var(--px-bg-0)" />
      <rect x="5" y="7" width="6" height="2" fill="var(--px-bg-0)" />
      <rect x="5" y="10" width="4" height="2" fill="var(--px-bg-0)" />
    </>
  ),
  [PixelIconName.Codex]: (
    <>
      <rect x="2" y="3" width="5" height="10" />
      <rect x="9" y="3" width="5" height="10" />
      <rect x="7" y="4" width="2" height="9" />
    </>
  ),
  [PixelIconName.Armory]: (
    <>
      <rect x="6" y="2" width="4" height="3" />
      <rect x="3" y="5" width="10" height="4" />
      <rect x="5" y="9" width="6" height="5" />
    </>
  ),
  [PixelIconName.Mic]: (
    <>
      <rect x="6" y="2" width="4" height="7" />
      <rect x="4" y="6" width="2" height="4" />
      <rect x="10" y="6" width="2" height="4" />
      <rect x="6" y="10" width="4" height="2" />
      <rect x="7" y="12" width="2" height="2" />
      <rect x="5" y="13" width="6" height="1" />
    </>
  ),
  [PixelIconName.MicOff]: (
    <>
      <rect x="6" y="2" width="4" height="6" />
      <rect x="2" y="2" width="2" height="2" />
      <rect x="4" y="4" width="2" height="2" />
      <rect x="10" y="10" width="2" height="2" />
      <rect x="12" y="12" width="2" height="2" />
      <rect x="5" y="13" width="6" height="1" />
    </>
  ),
  [PixelIconName.Speaker]: (
    <>
      <rect x="2" y="6" width="3" height="4" />
      <rect x="5" y="4" width="2" height="8" />
      <rect x="7" y="2" width="2" height="12" />
      <rect x="11" y="5" width="2" height="6" />
      <rect x="13" y="3" width="2" height="10" />
    </>
  ),
  [PixelIconName.SpeakerOff]: (
    <>
      <rect x="2" y="6" width="3" height="4" />
      <rect x="5" y="4" width="2" height="8" />
      <rect x="10" y="5" width="2" height="2" />
      <rect x="12" y="7" width="2" height="2" />
      <rect x="10" y="9" width="2" height="2" />
    </>
  ),
  [PixelIconName.Send]: (
    <>
      <rect x="2" y="7" width="9" height="2" />
      <rect x="9" y="5" width="2" height="6" />
      <rect x="11" y="6" width="2" height="4" />
      <rect x="13" y="7" width="1" height="2" />
    </>
  ),
  [PixelIconName.Stop]: <rect x="4" y="4" width="8" height="8" />,
  [PixelIconName.Expand]: (
    <>
      <rect x="2" y="2" width="5" height="2" />
      <rect x="2" y="2" width="2" height="5" />
      <rect x="9" y="12" width="5" height="2" />
      <rect x="12" y="9" width="2" height="5" />
      <rect x="5" y="5" width="6" height="6" fill="none" stroke="currentColor" strokeWidth="2" />
    </>
  ),
  [PixelIconName.Settings]: (
    <>
      <rect x="6" y="1" width="4" height="2" />
      <rect x="6" y="13" width="4" height="2" />
      <rect x="1" y="6" width="2" height="4" />
      <rect x="13" y="6" width="2" height="4" />
      <rect x="4" y="4" width="8" height="8" />
      <rect x="6" y="6" width="4" height="4" fill="var(--px-bg-0)" />
    </>
  ),
  [PixelIconName.Plug]: (
    <>
      <rect x="5" y="2" width="2" height="4" />
      <rect x="9" y="2" width="2" height="4" />
      <rect x="4" y="6" width="8" height="4" />
      <rect x="7" y="10" width="2" height="4" />
    </>
  ),
  [PixelIconName.Spark]: (
    <>
      <rect x="7" y="2" width="2" height="12" />
      <rect x="2" y="7" width="12" height="2" />
      <rect x="5" y="5" width="6" height="6" />
    </>
  ),
  [PixelIconName.Shield]: (
    <>
      <rect x="3" y="2" width="10" height="6" />
      <rect x="4" y="8" width="8" height="3" />
      <rect x="6" y="11" width="4" height="3" />
    </>
  ),
  [PixelIconName.Refresh]: (
    <>
      <rect x="4" y="3" width="8" height="2" />
      <rect x="2" y="5" width="2" height="6" />
      <rect x="12" y="5" width="2" height="6" />
      <rect x="4" y="11" width="8" height="2" />
      <rect x="10" y="1" width="2" height="4" />
    </>
  ),
  [PixelIconName.Plus]: (
    <>
      <rect x="7" y="3" width="2" height="10" />
      <rect x="3" y="7" width="10" height="2" />
    </>
  ),
  [PixelIconName.Check]: (
    <>
      <rect x="2" y="8" width="2" height="2" />
      <rect x="4" y="10" width="2" height="2" />
      <rect x="6" y="8" width="2" height="2" />
      <rect x="8" y="6" width="2" height="2" />
      <rect x="10" y="4" width="2" height="2" />
    </>
  ),
  [PixelIconName.Close]: (
    <>
      <rect x="3" y="3" width="2" height="2" />
      <rect x="11" y="3" width="2" height="2" />
      <rect x="5" y="5" width="2" height="2" />
      <rect x="9" y="5" width="2" height="2" />
      <rect x="7" y="7" width="2" height="2" />
      <rect x="5" y="9" width="2" height="2" />
      <rect x="9" y="9" width="2" height="2" />
      <rect x="3" y="11" width="2" height="2" />
      <rect x="11" y="11" width="2" height="2" />
    </>
  ),
  [PixelIconName.Alert]: (
    <>
      <rect x="7" y="2" width="2" height="7" />
      <rect x="7" y="11" width="2" height="3" />
    </>
  ),
  [PixelIconName.Keyboard]: (
    <>
      <rect x="1" y="4" width="14" height="8" />
      <rect x="3" y="6" width="2" height="2" fill="var(--px-bg-0)" />
      <rect x="6" y="6" width="2" height="2" fill="var(--px-bg-0)" />
      <rect x="9" y="6" width="2" height="2" fill="var(--px-bg-0)" />
      <rect x="12" y="6" width="1" height="2" fill="var(--px-bg-0)" />
      <rect x="4" y="9" width="8" height="2" fill="var(--px-bg-0)" />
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
      fill="currentColor"
      shapeRendering="crispEdges"
      className={className}
      aria-hidden={label ? undefined : true}
      aria-label={label}
      role={label ? "img" : undefined}
    >
      {ICON_PATHS[name]}
    </svg>
  );
}
