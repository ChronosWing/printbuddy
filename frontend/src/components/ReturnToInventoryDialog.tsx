import { useId, useState } from 'react';
import { createPortal } from 'react-dom';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { ApiError, api, type SpoolReturnBinding } from '../api/client';

const locationMessages = {
  cleared: 'Managed printer location cleared.',
  preserved: 'Existing location preserved.',
  deferred: 'Location clearance could not be verified safely. Check Spoolman.',
  failed: 'Location update failed. Check Spoolman.',
  disabled: 'Location synchronization is disabled for this printer.',
  unchanged: 'Location unchanged.',
};

export function ReturnToInventoryDialog({ binding, onClose, onResult }: {
  binding: SpoolReturnBinding;
  onClose: () => void;
  onResult?: () => void;
}) {
  const titleId = useId();
  const queryClient = useQueryClient();
  const [acknowledgedPreview, setAcknowledgedPreview] = useState<number | null>(null);
  const preview = useQuery({
    queryKey: ['spool-return-preview', binding],
    queryFn: () => api.previewSpoolReturn(binding),
    retry: false,
    refetchOnMount: 'always',
    refetchOnWindowFocus: false,
    gcTime: 0,
  });
  const confirm = useMutation({
    mutationFn: api.confirmSpoolReturn,
    retry: false,
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ['printerStatus', binding.printer_id] });
      void queryClient.invalidateQueries({ queryKey: ['spoolman-slot-assignments'] });
      void queryClient.invalidateQueries({ queryKey: ['spoolman-inventory-spools'] });
      void queryClient.invalidateQueries({ queryKey: ['spoolman-spool', binding.spoolman_spool_id] });
      onResult?.();
    },
  });
  const result = confirm.data;
  const slot = preview.data;
  const acknowledged = acknowledgedPreview === preview.dataUpdatedAt;
  const conflict = confirm.error instanceof ApiError && confirm.error.status === 409;
  const refresh = () => {
    setAcknowledgedPreview(null);
    confirm.reset();
    void preview.refetch();
  };

  return createPortal(
    <div className="fixed inset-0 z-[80] flex items-center justify-center bg-black/70 p-3"
      onClick={(event) => event.stopPropagation()}
      onKeyDown={(event) => {
        event.stopPropagation();
        if (event.key === 'Escape' && !confirm.isPending) onClose();
        if (event.key === 'Tab') {
          const controls = Array.from(event.currentTarget.querySelectorAll<HTMLElement>('button:not(:disabled), input:not(:disabled)'));
          const first = controls[0];
          const last = controls.at(-1);
          if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); }
          if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); }
        }
      }}>
      <section role="dialog" aria-modal="true" aria-labelledby={titleId}
        className="max-h-[95vh] w-full max-w-lg space-y-4 overflow-y-auto rounded-xl border border-bambu-dark-tertiary bg-bambu-dark p-4 text-white shadow-xl">
        <header className="flex items-center justify-between gap-2">
          <h2 id={titleId} className="text-lg font-bold">Return to Inventory</h2>
          <button type="button" autoFocus disabled={confirm.isPending} onClick={onClose} className="min-h-[44px] rounded-lg border border-bambu-dark-tertiary px-4 disabled:opacity-50">Close</button>
        </header>
        <p className="font-semibold">Physical spool #{binding.spoolman_spool_id}{slot && ` · ${slot.printer_name} · ${slot.label}`}</p>
        {preview.isFetching && <p role="status">Checking the printer and exact slot…</p>}
        {preview.isError && <p role="alert">{preview.error.message}</p>}
        {!result && !confirm.error && !preview.isFetching && slot && (slot.available ? <>
          <p className="text-sm text-bambu-gray-light">The spool record, remaining weight, and consumption history stay in Spoolman. {slot.location_enabled ? 'PrintBuddy clears its managed printer location only when safe.' : 'Location synchronization is disabled for this printer.'}</p>
          {slot.firmware_rfid_warning && <p className="rounded-lg border border-amber-500/50 bg-amber-500/10 p-3 text-sm text-amber-900 dark:text-amber-200">If the firmware still sees an RFID card on this toolhead, it can remove that card’s reusable Spoolman link. A later scan may need relinking.</p>}
          <label className="flex min-h-[44px] cursor-pointer items-center gap-3 rounded-lg border border-bambu-dark-tertiary p-3 text-sm">
            <input type="checkbox" className="h-5 w-5 shrink-0" checked={acknowledged} disabled={confirm.isPending}
              onChange={(event) => setAcknowledgedPreview(event.target.checked ? preview.dataUpdatedAt : null)} />
            I physically removed this spool from the selected slot.
          </label>
        </> : <p role="alert" className="text-sm">{slot.reason}</p>)}
        {confirm.error && <p role="alert" className="text-sm">{conflict ? confirm.error.message : 'The return could not be confirmed. Inspect the printer’s current assignment before attempting another change.'}</p>}
        {result && <div role="status" className="space-y-2 rounded-lg border border-bambu-dark-tertiary p-3 text-sm">
          <p className="font-semibold">{result.assignment === 'removed' ? 'Assignment removed.' : 'Firmware outcome unverified.'}</p>
          {result.assignment === 'unverified' && <p>Inspect the printer’s current assignment before attempting another change.</p>}
          {result.mirror === 'pending' && <p>PrintBuddy could not update its assignment mirror. Check the printer status before another change.</p>}
          <p>{locationMessages[result.location]}</p>
        </div>}
        {!result && <footer className="flex flex-wrap justify-end gap-2">
          {(preview.isError || !slot?.available || conflict) && !preview.isFetching && (!confirm.error || conflict) &&
            <button type="button" onClick={refresh} className="min-h-[44px] rounded-lg border border-bambu-dark-tertiary px-4">Refresh slot</button>}
          {slot?.available && !confirm.error && <button type="button"
            disabled={!acknowledged || preview.isFetching || preview.isError || confirm.isPending}
            onClick={() => confirm.mutate({ ...binding, expected_slot_fingerprint: slot.fingerprint, removal_acknowledged: true })}
            className="min-h-[44px] rounded-lg bg-blue-700 px-4 font-semibold text-white disabled:opacity-50">
            {confirm.isPending ? 'Verifying return…' : 'Confirm return'}
          </button>}
        </footer>}
      </section>
    </div>,
    document.body,
  );
}
