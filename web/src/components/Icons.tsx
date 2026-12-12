import type { SVGProps } from "react";

type IconProps = SVGProps<SVGSVGElement>;

function IconBase({
  size = 16,
  children,
  ...props
}: IconProps & { size?: number }) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.5"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      {...props}
    >
      {children}
    </svg>
  );
}

export function PlusIcon(props: IconProps & { size?: number }) {
  return (
    <IconBase {...props}>
      <path d="M8 3.25v9.5M3.25 8h9.5" />
    </IconBase>
  );
}

export function SearchIcon(props: IconProps & { size?: number }) {
  return (
    <IconBase {...props}>
      <circle cx="7.25" cy="7.25" r="4.5" />
      <path d="m10.75 10.75 2.75 2.75" />
    </IconBase>
  );
}

export function ArrowUpIcon(props: IconProps & { size?: number }) {
  return (
    <IconBase {...props}>
      <path d="M8 12.5V3.5M4.25 7.25 8 3.5l3.75 3.75" />
    </IconBase>
  );
}

export function CheckIcon(props: IconProps & { size?: number }) {
  return (
    <IconBase {...props}>
      <path d="M3.25 8.25 6.5 11.5 12.75 4.75" />
    </IconBase>
  );
}

export function CloseIcon(props: IconProps & { size?: number }) {
  return (
    <IconBase {...props}>
      <path d="M4 4l8 8M12 4l-8 8" />
    </IconBase>
  );
}

export function PanelRightIcon(props: IconProps & { size?: number }) {
  return (
    <IconBase {...props}>
      <rect x="2" y="2.5" width="12" height="11" rx="2" />
      <path d="M10 2.5v11" />
    </IconBase>
  );
}

export function TasksIcon(props: IconProps & { size?: number }) {
  return (
    <IconBase {...props}>
      <rect x="2.25" y="2.75" width="11.5" height="10.5" rx="2" />
      <path d="M5.25 6.25h5.5M5.25 9.5h3.5" />
    </IconBase>
  );
}

export function SpecIcon(props: IconProps & { size?: number }) {
  return (
    <IconBase {...props}>
      <path d="M4 2.25h5.5L12.5 5.25v8.5h-8.5v-11.5Z" />
      <path d="M9.25 2.5v3h3" />
      <path d="M6 8.25h4M6 10.75h3" />
    </IconBase>
  );
}

export function ShieldIcon(props: IconProps & { size?: number }) {
  return (
    <IconBase {...props}>
      <path d="M8 2 13 4v4c0 3-2 5-5 6-3-1-5-3-5-6V4l5-2Z" />
    </IconBase>
  );
}

export function PluginsIcon(props: IconProps & { size?: number }) {
  return (
    <IconBase {...props}>
      <path d="M6.25 2.5h3.5v2a1.25 1.25 0 1 1 0 2.5v2h2a1.25 1.25 0 1 1 0 2.5v2h-7.5v-7.5h2v-3.5Z" />
    </IconBase>
  );
}

export function RefreshIcon(props: IconProps & { size?: number }) {
  return (
    <IconBase {...props}>
      <path d="M13 8a5 5 0 1 1-1.46-3.54L13 6" />
      <path d="M13 2.75V6H9.75" />
    </IconBase>
  );
}

export function SunMoonIcon(props: IconProps & { size?: number }) {
  return (
    <IconBase {...props}>
      <circle cx="8" cy="8" r="3" />
      <path d="M8 2v1.25M8 12.75V14M2 8h1.25M12.75 8H14M3.75 3.75l.9.9M11.35 11.35l.9.9M12.25 3.75l-.9.9M4.65 11.35l-.9.9" />
    </IconBase>
  );
}

export function ChevronDownIcon(props: IconProps & { size?: number }) {
  return (
    <IconBase {...props}>
      <path d="M4.25 6.25 8 10l3.75-3.75" />
    </IconBase>
  );
}

export function MenuIcon(props: IconProps & { size?: number }) {
  return (
    <IconBase {...props}>
      <path d="M2.5 4.5h11M2.5 8h11M2.5 11.5h11" />
    </IconBase>
  );
}

export function SparkIcon(props: IconProps & { size?: number }) {
  return (
    <IconBase {...props}>
      <path d="M8 2.25 9.4 6.1 13.25 7.5 9.4 8.9 8 12.75 6.6 8.9 2.75 7.5 6.6 6.1 8 2.25Z" />
    </IconBase>
  );
}

export function FolderIcon(props: IconProps & { size?: number }) {
  return (
    <IconBase {...props}>
      <path d="M2 4.25A1.5 1.5 0 0 1 3.5 2.75h2.6l1.35 1.5H12.5A1.5 1.5 0 0 1 14 5.75v6A1.5 1.5 0 0 1 12.5 13.25h-9A1.5 1.5 0 0 1 2 11.75v-7.5Z" />
    </IconBase>
  );
}
