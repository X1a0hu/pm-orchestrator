import { useId, useLayoutEffect, useRef, useState, type CSSProperties, type ReactNode } from "react";
import { ChevronDown, Search, X } from "lucide-react";
import type { ProjectDetailResponse } from "../types/api";
import { MenuIcon } from "./Icons";

interface ReviewPageProps {
  title: string;
  label: string;
  className: string;
  detail: ProjectDetailResponse | null;
  onOpenMobileSidebar: () => void;
  actions?: ReactNode;
  children: ReactNode;
}

export function ReviewPage({title, label, className, detail, onOpenMobileSidebar, actions, children}: ReviewPageProps) {
  const folder = detail?.workspace_path?.split(/[\\/]/).filter(Boolean).at(-1);
  const subtitle = [folder, detail?.title].filter(Boolean).join(" · ");
  return <section className={"main-stage review-page review-document " + className} aria-label={label}>
    <header className="stage-header">
      <div className="stage-header-left">
        <button type="button" className="icon-btn mobile-menu-btn" aria-label="打开侧栏" onClick={onOpenMobileSidebar}>
          <MenuIcon size={16}/>
        </button>
        <div className="stage-title-stack">
          <span className="stage-title">{title}</span>
          <span className="stage-subtitle" title={detail?.workspace_path}>{subtitle || (detail ? "当前会话" : "选择项目会话")}</span>
        </div>
      </div>
      {actions && <div className="stage-header-right">{actions}</div>}
    </header>
    <div className="page-scroll"><div className="page-inner">{children}</div></div>
  </section>;
}

export function ReviewNav<T extends string>({label, items, value, onChange}: {
  label: string; items: readonly {id: T; label: string; count?: number}[]; value: T; onChange: (id: T) => void;
}) {
  const row = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const strip = row.current;
    const active = strip?.querySelector('[aria-pressed="true"]');
    if (!strip || !active) return;
    const reveal = () => {
      const bounds = strip.getBoundingClientRect();
      const button = active.getBoundingClientRect();
      if (button.left < bounds.left) strip.scrollLeft -= bounds.left - button.left + 6;
      else if (button.right > bounds.right) strip.scrollLeft += button.right - bounds.right + 6;
    };
    reveal();
    const observer = new ResizeObserver(reveal);
    observer.observe(strip);
    return () => observer.disconnect();
  }, [value]);
  return <div ref={row} className="review-nav" role="group" aria-label={label}>
    {items.map(item => <button type="button" key={item.id} aria-pressed={value === item.id} onClick={() => onChange(item.id)}>
      {item.label}{item.count != null && <span>{item.count}</span>}
    </button>)}
  </div>;
}

export function ReviewSearch({label, placeholder, value, onChange}: {
  label: string; placeholder?: string; value: string; onChange: (value: string) => void;
}) {
  const input = useRef<HTMLInputElement>(null);
  return <div className="review-search">
    <Search size={16} aria-hidden/>
    <input ref={input} type="search" value={value} aria-label={label} placeholder={placeholder ?? label}
      onChange={event => onChange(event.target.value)}/>
    {value && <button type="button" aria-label="清空搜索" onClick={() => { onChange(""); input.current?.focus(); }}>
      <X size={15} aria-hidden/>
    </button>}
  </div>;
}

export function ReviewBadge({tone = "neutral", children}: {
  tone?: "neutral" | "accent" | "success" | "warning" | "danger"; children: ReactNode;
}) {
  return <span className="review-badge" data-tone={tone}>{children}</span>;
}

// Only show the control when the actual wrapped text overflows at this width.
export function ReviewText({label, text, lines = 4, className = ""}: {
  label: string; text: string; lines?: number; className?: string;
}) {
  const id = useId();
  const body = useRef<HTMLParagraphElement>(null);
  const [expanded, setExpanded] = useState(false);
  const [overflows, setOverflows] = useState(false);
  useLayoutEffect(() => {
    const node = body.current;
    if (!node) return;
    const check = () => {
      if (!node.clientWidth) return;
      const style = getComputedStyle(node);
      const limit = parseFloat(style.lineHeight) * lines;
      const clipped = node.scrollHeight > limit + 1;
      setOverflows(clipped);
      if (!clipped) setExpanded(false);
    };
    check();
    const observer = new ResizeObserver(check);
    observer.observe(node);
    return () => observer.disconnect();
  }, [text, lines]);
  return <div className={"review-text " + className} style={{"--review-lines": lines} as CSSProperties}>
    <p ref={body} id={id} data-expanded={expanded}>{text}</p>
    {overflows && <button type="button" className="review-toggle" aria-controls={id} aria-expanded={expanded}
      aria-label={(expanded ? "收起" : "展开") + label} onClick={() => setExpanded(!expanded)}>
      <ChevronDown size={16} aria-hidden/>
    </button>}
  </div>;
}
