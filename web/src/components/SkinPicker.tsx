import { useRef } from "react";
import { Check, Palette, X } from "lucide-react";
import { skinNames, type Skin } from "../utils/skin";

export function SkinPicker({skin, onChange}: {skin: Skin; onChange: (value: Skin) => void}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const active = useRef<HTMLButtonElement>(null);
  const label = "切换外观，当前为" + skinNames[skin];
  return <>
    <button type="button" className="icon-btn skin-trigger" title={label} aria-label={label} aria-haspopup="dialog"
      onClick={() => {
        dialog.current?.showModal();
        active.current?.focus();
      }}>
      <Palette size={18} aria-hidden/>
    </button>
    <dialog className="app-dialog skin-picker" aria-label="切换外观" ref={dialog}
      onClick={event => { if (event.target === event.currentTarget) dialog.current?.close(); }}>
      <div className="dialog-head">
        <h2 className="ask-card-title">切换外观</h2>
        <button type="button" className="icon-btn" aria-label="关闭外观设置" onClick={() => dialog.current?.close()}>
          <X size={17} aria-hidden/>
        </button>
      </div>
      <div className="skin-options">
        {(Object.keys(skinNames) as Skin[]).map(id => <button key={id} type="button" aria-pressed={id === skin}
          ref={id === skin ? active : null} onClick={() => { onChange(id); dialog.current?.close(); }}>
          <span className="skin-sample" aria-hidden="true">
            <span data-skin={id === "system" ? "daylight" : id}/>
            {id === "system" && <span data-skin="midnight"/>}
          </span>
          {skinNames[id]}{id === skin && <Check size={16} aria-hidden/>}
        </button>)}
      </div>
    </dialog>
  </>;
}
