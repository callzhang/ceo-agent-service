import { useRef, useState } from "react";

import { command, getResource } from "../api/console";

type RecoveryOperation = { label: string; effect: string } & (
  | { operation: "retry_current_input" | "resume_stalled"; run_id: number }
  | { operation: "check_dingtalk_reply"; action_attempt_id: number }
  | { operation: "check_oa_return"; candidate_id: number; review_id: number; action_attempt_id: number }
  | { operation: "check_wechat_delivery"; delivery_id: number }
  | { operation: "check_meeting_delivery" | "continue_meeting_calendar"; delivery_key: string }
  | { operation: "continue_email_after_move"; move_action_id: string }
);

interface Recovery {
  execution_generation?: string;
  version?: string;
  reason: string;
  operations: RecoveryOperation[];
}

export function RecoveryPanel({ url, enabled, onChange }: { url: string; enabled: boolean; onChange?: () => void }) {
  const [recovery, setRecovery] = useState<Recovery | null>(null);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const pending = useRef(false);

  async function handleOperation(operation?: RecoveryOperation) {
    if (pending.current) return;
    pending.current = true;
    setBusy(true);
    setMessage("");
    setError("");
    try {
      if (operation && recovery) {
        const { label, effect, ...binding } = operation;
        const version = recovery.version === undefined
          ? { execution_generation: recovery.execution_generation } : { version: recovery.version };
        const result = await command(url, { ...binding, ...version });
        setRecovery(null);
        setMessage(result.message);
        onChange?.();
      } else {
        const response = await getResource(url);
        setRecovery(response.item as unknown as Recovery);
      }
    } catch (reason: unknown) {
      setRecovery(null);
      setError(reason instanceof Error ? reason.message : "恢复操作失败");
      if (operation) onChange?.();
    } finally {
      pending.current = false;
      setBusy(false);
    }
  }

  return <div>
    {enabled && !recovery && <button type="button" className="secondary-button" disabled={busy} onClick={() => void handleOperation()}>查看恢复选项</button>}
    {enabled && recovery && <div>
      {recovery.reason && <p>{recovery.reason}</p>}
      {recovery.operations.map((operation) => <div key={operation.operation}>
        <p>{operation.effect}</p>
        <button type="button" className="secondary-button" disabled={busy} onClick={() => void handleOperation(operation)}>{operation.label}</button>
      </div>)}
    </div>}
    {message && <p role="status">{message}</p>}
    {error && <p role="alert">{error}</p>}
  </div>;
}
