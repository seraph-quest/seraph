import {
  BadgeTone,
  ButtonVariant,
  FrameVariant,
  PixelIconName,
  VpnConnectivityState,
  type VpnConnectivityStatus,
} from "../../types";
import { PixelBadge } from "./PixelBadge";
import { PixelButton } from "./PixelButton";
import { PixelFrame } from "./PixelFrame";
import { PixelIcon } from "./PixelIcon";

export interface VpnConnectivityBannerProps {
  vpnStatus?: VpnConnectivityStatus | null;
  reconnecting?: boolean;
  onReconnect: () => void;
  onOpenArmory?: () => void;
}

const BANNER_TITLES: Record<Exclude<VpnConnectivityState, VpnConnectivityState.Connected>, string> = {
  [VpnConnectivityState.SidestoreRefreshSuspected]: "SideStore VPN Displaced Tailscale",
  [VpnConnectivityState.TailscaleOffline]: "Tailscale VPN Offline",
  [VpnConnectivityState.HostUnreachable]: "Seraph Host Unreachable",
};

export function VpnConnectivityBanner({
  vpnStatus,
  reconnecting = false,
  onReconnect,
  onOpenArmory,
}: VpnConnectivityBannerProps) {
  if (!vpnStatus || vpnStatus.state === VpnConnectivityState.Connected) {
    return null;
  }

  const title = BANNER_TITLES[vpnStatus.state];
  const badgeTone =
    vpnStatus.state === VpnConnectivityState.SidestoreRefreshSuspected
      ? BadgeTone.NeedsYou
      : BadgeTone.Blocked;

  return (
    <div className="px-vpn-banner-wrap" data-testid="vpn-connectivity-banner" role="status">
      <PixelFrame variant={FrameVariant.Alert} className="px-vpn-banner">
        <div className="px-row-between">
          <div className="px-row-gap">
            <PixelIcon name={PixelIconName.Alert} />
            <strong>{title}</strong>
            <PixelBadge tone={badgeTone}>
              {vpnStatus.other_vpn_active && !vpnStatus.tailscale_interface_up ? "Other VPN" : "Offline"}
            </PixelBadge>
          </div>
          <div className="px-row-gap">
            <PixelButton
              variant={ButtonVariant.Primary}
              disabled={reconnecting}
              onClick={onReconnect}
            >
              <PixelIcon name={PixelIconName.Refresh} />
              <span>{reconnecting ? "Checking..." : "Reconnect"}</span>
            </PixelButton>
            {onOpenArmory ? (
              <PixelButton variant={ButtonVariant.Ghost} onClick={onOpenArmory}>
                <span>Open System</span>
              </PixelButton>
            ) : null}
          </div>
        </div>
        <div className="px-muted">{vpnStatus.detail}</div>
      </PixelFrame>
    </div>
  );
}
