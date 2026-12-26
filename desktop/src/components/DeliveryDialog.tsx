import { useEffect, useRef, useState } from 'react'

import { prepareDelivery, type DeliveryDraft } from '../agent/deliveryDraft'
import type { DeliveryRequirement } from '../api/types'
import './DeliveryDialog.css'

interface Props {
  initial: DeliveryDraft
  onCancel: () => void
  onSend: (draft: DeliveryDraft, delivery?: DeliveryRequirement) => void
}

export default function DeliveryDialog({ initial, onCancel, onSend }: Props): React.JSX.Element {
  const dialog = useRef<HTMLDialogElement>(null)
  const [draft, setDraft] = useState(initial)
  const delivery = prepareDelivery(draft)
  const csv = draft.check === 'csv'

  useEffect(() => {
    const el = dialog.current!
    el.showModal()
    return () => el.close()
  }, [])

  return (
    <dialog
      ref={dialog}
      className="delivery-dialog"
      aria-label="确认交付要求"
      onCancel={onCancel}
    >
      <h3>确认交付要求</h3>
      <p>请核对工作区相对路径。工具权限单独检查。按原文发送时，系统只自动识别原文中的要求。</p>
      <div className="delivery-fields">
        <label className="delivery-wide">
          输出文件
          <input value={draft.output} placeholder="reports/report.md" autoComplete="off"
            onChange={(event) => setDraft({ ...draft, output: event.target.value })} />
        </label>
        <label>
          文件要求
          <select value={draft.action}
            onChange={(event) => setDraft({ ...draft, action: event.target.value as DeliveryDraft['action'] })}>
            <option value="create">必须新建</option>
            <option value="write">本次写入，可更新已有文件</option>
            <option value="reuse">可复用已有文件</option>
          </select>
        </label>
        <label>
          发布要求
          <select value={draft.publication}
            onChange={(event) => setDraft({ ...draft, publication: event.target.value as DeliveryDraft['publication'] })}>
            <option value="publish">发布为交付物</option>
            <option value="private">不发布</option>
            <option value="any">未指定</option>
          </select>
        </label>
        {draft.publication === 'publish' ? (
          <label className="delivery-wide delivery-checkbox">
            <input type="checkbox" checked={draft.matchFinal}
              onChange={(event) => setDraft({ ...draft, matchFinal: event.target.checked })} />
            发布副本须与工作区最终版本一致
          </label>
        ) : null}
        <label className="delivery-wide">
          内容核验
          <select value={draft.check}
            onChange={(event) => setDraft({ ...draft, check: event.target.value as DeliveryDraft['check'] })}>
            <option value="review">内容由我复核，标记为待核实</option>
            <option value="csv">重算 CSV 单列整数合计</option>
            <option value="exact">逐字核对指定文本</option>
            <option value="file">只核对文件和发布，无内容要求</option>
          </select>
        </label>
        {csv ? (
          <>
            <label>
              输入文件
              <input value={draft.input} placeholder="sales.csv" autoComplete="off"
                onChange={(event) => setDraft({ ...draft, input: event.target.value })} />
            </label>
            <label>
              求和列名
              <input value={draft.column} placeholder="amount" autoComplete="off"
                onChange={(event) => setDraft({ ...draft, column: event.target.value })} />
            </label>
            <p className="delivery-wide">
              授权 TaskMind 在运行开始时读取该 UTF-8 CSV（最大 8 MiB），按当时版本重算。
              列名须唯一，数据须逐行为整数，允许正负号，不能有空格或空行。
              输出须为单行“合计=整数”，末尾可换行一次。
            </p>
          </>
        ) : null}
        {draft.check === 'file' && draft.input ? (
          <p className="delivery-wide">原文涉及 CSV 汇总时，未核对的合计会标为待核实。</p>
        ) : null}
        {draft.check === 'exact' ? (
          <label className="delivery-wide">
            指定文本（随请求发送给模型，保留空格与换行）
            <textarea rows={3} maxLength={100000} value={draft.text}
              onChange={(event) => setDraft({ ...draft, text: event.target.value })} />
          </label>
        ) : null}
        {csv || draft.check === 'exact' ? (
          <label className="delivery-wide delivery-checkbox">
            <input type="checkbox" checked={draft.extraReview}
              onChange={(event) => setDraft({ ...draft, extraReview: event.target.checked })} />
            还有其他内容需人工复核
          </label>
        ) : null}
      </div>
      {typeof delivery === 'string' ? <p role="alert">{delivery}</p> : null}
      <div className="delivery-actions">
        <button className="btn btn-sm" type="button" onClick={onCancel}>返回编辑</button>
        <button className="btn btn-sm" type="button" onClick={() => onSend(draft)}>按原文发送</button>
        <button className="btn btn-primary btn-sm" type="button"
          disabled={typeof delivery === 'string'}
          onClick={() => { if (typeof delivery !== 'string') onSend(draft, delivery) }}>
          {csv ? '授权读取并发送' : '确认并发送'}
        </button>
      </div>
    </dialog>
  )
}
