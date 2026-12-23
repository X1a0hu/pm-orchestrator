import { useEffect, useId, useLayoutEffect, useRef, useState, type KeyboardEvent, type RefObject } from "react";
import { AtSign, Check, CheckCircle2, SlidersHorizontal, X } from "lucide-react";
import type { HarnessesResponse, ProjectHarnessConfig, RoleManifest } from "../types/api";
import { advisorId, matchingAdvisors, mentionAt, selectableRoles, selectionLabel, toggleSelection,
  type Selection } from "../utils/consultation";
import { modelLabel, roleLabel } from "../utils/format";
import { useWorkspaceRoles } from "../utils/modelConfig";
import { BotAvatar } from "./BotAvatar";

interface Props {
  roles: RoleManifest[];
  engines: HarnessesResponse | null;
  config: ProjectHarnessConfig;
  selected: Selection;
  onChange: (next: Selection) => void;
  onSettings?: (role: string) => void;
  error?: string;
  disabled?: boolean;
}

function PickerDialog({roles, config, engines, selected, error, onChange, onSettings, onClose}: Props & {onClose: () => void}) {
  const ref = useRef<HTMLDialogElement>(null);
  const title = useId();
  const [draft, setDraft] = useState(selected);
  const limit = config.max_consultants ?? 3;
  const count = draft?.length ?? 0;
  const invalid = count > limit || draft?.some(id => !roles.some(r => r.id === id));
  useLayoutEffect(() => {
    const dialog = ref.current!;
    dialog.showModal();
    return () => dialog.close();
  }, []);
  return <dialog className="app-dialog consultant-picker" ref={ref} aria-labelledby={title}
    onCancel={event => { event.preventDefault(); event.stopPropagation(); onClose(); }}>
    <div className="dialog-head">
      <h2 id={title} className="ask-card-title">本轮咨询</h2>
      <button type="button" className="icon-btn" aria-label="关闭成员选择" onClick={onClose}><X size={17}/></button>
    </div>
    <div className="dialog-body">
      <div className="consultant-modes" role="group" aria-label="咨询方式">
        <button type="button" aria-pressed={!draft} onClick={() => setDraft(undefined)}>PM 按需邀请</button>
        <button type="button" aria-pressed={draft?.length === 0} onClick={() => setDraft([])}>仅 PM 回答</button>
      </div>
      <div className="consultant-hint">点名后，所选成员分别只读分析，PM 汇总意见。问题和附件会发给各自配置的引擎。</div>
      <div className="consultant-heading">
        <strong>点名成员</strong>
        <span aria-live="polite">已选 {count} / {limit}</span>
        {onSettings && <button type="button" onClick={() => onSettings("")}>调整上限</button>}
      </div>
      {error ? <span className="field-helper field-helper--error" role="alert">{error}</span> :
        !limit ? <span className="field-helper">当前设置仅允许 PM 回答。可在默认模型中调整每轮咨询人数。</span> :
        !roles.length ? <span className="field-helper">暂无可选成员</span> :
        <div className="consultant-options">{roles.map(role => {
          const id = role.id;
          const name = roleLabel(id);
          const active = !!draft?.includes(id);
          const model = modelLabel(engines, config, id, advisorId(id));
          return <div key={id} className="consultant-option" data-active={active}>
            <button type="button" aria-pressed={active} disabled={!active && count >= limit}
              onClick={() => setDraft(toggleSelection(draft, id, limit))} title={name + " · " + model}>
              <BotAvatar roleId={id} size={34}/>
              <span><strong>{name}</strong><small>{model}</small></span>
              <span className="consultant-check">{active && <Check size={14} strokeWidth={3}/>}</span>
            </button>
            {onSettings && <button type="button" className="icon-btn" title={"设置" + name + "的咨询模型"}
              aria-label={"设置" + name + "的咨询模型"} onClick={() => onSettings(advisorId(id))}>
              <SlidersHorizontal size={15}/>
            </button>}
          </div>;
        })}</div>}
      {invalid && <span className="field-helper field-helper--error" role="alert">名单或咨询上限已变化，请重新选择成员。</span>}
    </div>
    <div className="dialog-foot">
      <button type="button" className="btn" onClick={onClose}>取消</button>
      <button type="button" className="btn btn--primary" disabled={invalid} onClick={() => onChange(draft)}>
        {count ? "确定点名 " + count + " 人" : "确定"}
      </button>
    </div>
  </dialog>;
}

function ConsultantPicker(props: Props) {
  const [open, setOpen] = useState(false);
  return <>
    <button type="button" className="pick-advisors" title={"点名咨询 · " + selectionLabel(props.selected)}
      aria-label={"点名咨询 · " + selectionLabel(props.selected)} aria-haspopup="dialog"
      data-selected={!!props.selected} disabled={props.disabled} onClick={() => setOpen(true)}>
      <AtSign size={16} aria-hidden/><span>点名</span>
    </button>
    {open && <PickerDialog {...props} onClose={() => setOpen(false)} onChange={next => {
      setOpen(false);
      props.onChange(next);
    }}/>}
  </>;
}

// Reused by the main composer and the new-session dialog. The input is kept
// verbatim until a person is explicitly chosen with the keyboard or pointer.
export function useConsultation({roles, workspace, config, engines, disabled, enabled, input, text, setText, onSettings}: {
  roles: RoleManifest[]; workspace?: string; config: ProjectHarnessConfig; engines: HarnessesResponse | null;
  disabled: boolean; enabled: boolean; input: RefObject<HTMLTextAreaElement | null>;
  text: string; setText: (value: string) => void; onSettings?: (role: string) => void;
}) {
  const [selection, setSelection] = useState<Selection>();
  const [cursor, setCursor] = useState(-1);
  const [index, setIndex] = useState(0);
  const optionsId = useId();
  const available = useWorkspaceRoles(roles, enabled ? workspace : undefined);
  const advisors = selectableRoles(available.roles);
  const limit = config.max_consultants ?? 3;
  const selected = enabled ? selection : undefined;
  const token = enabled && !disabled && cursor >= 0 && (selected?.length ?? 0) < limit ? mentionAt(text, cursor) : undefined;
  const matches = token ? matchingAdvisors(advisors, selected, token.query) : [];
  const current = Math.min(index, matches.length - 1);
  const activeOption = current < 0 ? undefined : optionsId + "-" + current;
  const invalid = !!selected && (selected.length > limit || selected.some(id => !advisors.some(r => r.id === id)));
  useEffect(() => {
    setSelection(undefined);
    setCursor(-1);
  }, [workspace]);
  useEffect(() => {
    if (activeOption) document.getElementById(activeOption)?.scrollIntoView({block: "nearest"});
  }, [activeOption]);

  function select(next: Selection, caret?: number) {
    setSelection(next);
    setCursor(-1);
    requestAnimationFrame(() => {
      input.current?.focus();
      if (caret !== undefined) input.current?.setSelectionRange(caret, caret);
    });
  }
  function mention(id: string) {
    if (!token || !input.current || input.current.value !== text) return;
    setText(text.slice(0, token.start) + text.slice(token.end));
    select(toggleSelection(selected, id, limit), token.start);
  }
  function changed(element: HTMLTextAreaElement, composing = false) {
    setText(element.value);
    setCursor(composing || element.selectionStart !== element.selectionEnd ? -1 : element.selectionStart);
    setIndex(0);
  }
  function handleKey(event: KeyboardEvent<HTMLTextAreaElement>) {
    // Some IMEs dispatch the final Enter after compositionend with keyCode 229.
    // Leave it to the input method, never interpret it as selection or send.
    if (event.nativeEvent.isComposing || event.nativeEvent.keyCode === 229) return true;
    if (!activeOption) return false;
    if (event.key === "Escape") setCursor(-1);
    else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      setIndex((current + (event.key === "ArrowDown" ? 1 : -1) + matches.length) % matches.length);
    } else if (event.key === "Enter" && !event.shiftKey) mention(matches[current].id);
    else return false;
    event.preventDefault();
    return true;
  }
  return {
    selected, invalid, select, handleKey,
    reset: () => { setSelection(undefined); setCursor(-1); },
    inputProps: {
      "aria-autocomplete": "list" as const,
      "aria-controls": activeOption ? optionsId : undefined,
      "aria-activedescendant": activeOption,
      onChange: (e: React.ChangeEvent<HTMLTextAreaElement>) => changed(e.currentTarget, (e.nativeEvent as InputEvent).isComposing),
      onCompositionStart: () => setCursor(-1),
      onCompositionEnd: (e: React.CompositionEvent<HTMLTextAreaElement>) => changed(e.currentTarget),
      onBlur: () => setCursor(-1),
      onSelect: (e: React.SyntheticEvent<HTMLTextAreaElement>) => {
        if (cursor !== e.currentTarget.selectionStart || cursor !== e.currentTarget.selectionEnd) setCursor(-1);
      },
    },
    suggestions: activeOption && <div className="mention-matches" role="listbox" id={optionsId} aria-label="点名成员">
      {matches.map(({id}, i) => <button type="button" tabIndex={-1} id={optionsId + "-" + i} key={id}
        role="option" aria-selected={current === i} onMouseDown={e => e.preventDefault()} onClick={() => mention(id)}>
        <BotAvatar roleId={id} size={24}/><strong>{roleLabel(id)}</strong>
        <small>{modelLabel(engines, config, id, advisorId(id))}</small>
      </button>)}
    </div>,
    picker: enabled && <ConsultantPicker roles={advisors} error={available.error} engines={engines} config={config}
      selected={selection} onChange={select} onSettings={onSettings} disabled={disabled}/>,
    chips: selected && <div className="consultant-chips" role="group" aria-label="本轮咨询成员">
      {!selected.length ? <button type="button" disabled={disabled} onClick={() => select(undefined)}
        title="恢复 PM 按需邀请"><CheckCircle2 size={14}/>仅 PM 回答<X size={13}/></button> :
        selected.map(id => <button key={id} type="button" disabled={disabled} aria-label={"取消点名" + roleLabel(id)}
          onClick={() => select(toggleSelection(selected, id, limit))} title={modelLabel(engines, config, id, advisorId(id))}>
          <BotAvatar roleId={id} size={20}/><span>{roleLabel(id)}</span><X size={13}/>
        </button>)}
      {invalid && <span role="alert">名单或咨询上限已变化，请重新点名。</span>}
    </div>,
  };
}
