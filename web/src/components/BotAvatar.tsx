import { useId } from "react";

export type BotMood = "idle" | "working" | "waiting" | "ok" | "alert";

interface BotAvatarProps {
  roleId: string;
  instanceId?: string;
  size?: number;
  mood?: BotMood;
}

function roleColorVar(roleId: string, instanceId = ""): string {
  const lowered = instanceId.toLowerCase();
  if (roleId === "pm") return "var(--bot-pm)";
  if (roleId === "ui") return "var(--bot-ui)";
  if (roleId === "architect") return "var(--bot-architect)";
  if (roleId === "security") return "var(--bot-security)";
  if (roleId === "qa") return "var(--bot-qa)";
  if (roleId === "devops") return "var(--bot-devops)";
  if (roleId === "docs") return "var(--bot-docs)";
  if (lowered.includes("front")) return "var(--bot-frontend)";
  if (lowered.includes("back")) return "var(--bot-backend)";
  return "var(--bot-implementer)";
}

/**
 * Geometric cursor-triangle mascot inspired by Grok Bot / OpenMausBot roster avatars.
 * Each role carries a consistent identity color and subtle eye expression for live state.
 */
export function BotAvatar({
  roleId,
  instanceId = "",
  size = 36,
  mood = "idle",
}: BotAvatarProps) {
  const gradId = useId();
  const baseColor = roleColorVar(roleId, instanceId);

  return (
    <span
      className="bot-avatar"
      style={{ width: size, height: size }}
      aria-hidden="true"
    >
      <svg
        width={size}
        height={size}
        viewBox="0 0 48 48"
        fill="none"
        xmlns="http://www.w3.org/2000/svg"
      >
        <defs>
          <linearGradient
            id={gradId}
            x1="8"
            y1="6"
            x2="42"
            y2="42"
            gradientUnits="userSpaceOnUse"
          >
            <stop offset="0%" stopColor={baseColor} stopOpacity="1" />
            <stop offset="100%" stopColor={baseColor} stopOpacity="0.72" />
          </linearGradient>
        </defs>

        {/* Rounded directional cursor-mascot silhouette */}
        <path
          d="M12.6 8.2C10.5 7.2 8.2 9.1 8.8 11.4L14.5 36.8C15.1 39.4 18.4 40.2 20.1 38.2L25.4 31.8L37.4 27.6C39.8 26.8 39.9 23.4 37.6 22.3L12.6 8.2Z"
          fill={`url(#${gradId})`}
        />

        {/* Subtle glossy edge highlight */}
        <path
          d="M12.6 8.2C10.5 7.2 8.2 9.1 8.8 11.4L14.5 36.8C15.1 39.4 18.4 40.2 20.1 38.2L25.4 31.8L37.4 27.6C39.8 26.8 39.9 23.4 37.6 22.3L12.6 8.2Z"
          stroke="rgba(255,255,255,0.2)"
          strokeWidth="1.2"
        />

        {/* Minimalist expressive face */}
        {mood === "working" ? (
          <>
            <rect x="16.5" y="19" width="4.4" height="2.4" rx="1.2" fill="#ffffff" />
            <rect x="23" y="21.5" width="4.4" height="2.4" rx="1.2" fill="#ffffff" />
          </>
        ) : mood === "alert" ? (
          <>
            <circle cx="18.8" cy="20.5" r="2.3" fill="#ffffff" />
            <circle cx="25.2" cy="22.8" r="2.3" fill="#ffffff" />
            <path
              d="M18.6 27.2h5.2"
              stroke="#ffffff"
              strokeWidth="1.9"
              strokeLinecap="round"
            />
          </>
        ) : mood === "waiting" ? (
          <>
            <circle cx="18.8" cy="20.2" r="2.2" fill="#ffffff" />
            <circle cx="25.2" cy="22.4" r="2.2" fill="#ffffff" />
            <circle cx="21.2" cy="26.8" r="1.5" fill="#ffffff" />
          </>
        ) : (
          <>
            <circle cx="18.6" cy="20.2" r="2.3" fill="#ffffff" />
            <circle cx="25" cy="22.4" r="2.3" fill="#ffffff" />
            <path
              d="M19.2 26.3c1.3 1.4 3.2 1.6 4.7.5"
              stroke="#ffffff"
              strokeWidth="1.8"
              strokeLinecap="round"
            />
          </>
        )}
      </svg>

      {mood === "working" || mood === "waiting" || mood === "alert" ? (
        <span
          className={`bot-presence-badge bot-presence-badge--${mood}`}
        />
      ) : null}
    </span>
  );
}
