import { useEffect, useId, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { ChevronDown, Printer, RefreshCw } from 'lucide-react';
import { api, ApiError, type CloudDevice } from '../api/client';
import { Button } from './Button';
import { useAuth } from '../contexts/AuthContext';

export function CloudPrinters() {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  return (
    <section className="mb-6 rounded-lg border border-bambu-dark-tertiary bg-bambu-dark">
      <button
        type="button"
        className="flex w-full items-center gap-2 p-3 text-sm text-white"
        aria-expanded={open}
        onClick={() => setOpen(!open)}
      >
        <Printer className="h-4 w-4 text-bambu-green" />
        {t('profiles.cloudPrinters')}
        <ChevronDown className={open ? 'ml-auto h-4 w-4 rotate-180' : 'ml-auto h-4 w-4'} />
      </button>
      {open && <DeviceList />}
    </section>
  );
}

function DeviceList() {
  const { t } = useTranslation();
  const client = useQueryClient();
  const viewId = useId();
  const { hasPermission } = useAuth();
  const canImport = hasPermission('printers:create');
  const { data: printers } = useQuery({
    queryKey: ['printers'], queryFn: api.getPrinters, enabled: canImport,
  });
  const { data, dataUpdatedAt, isFetching, error, refetch } = useQuery({
    queryKey: ['boundCloudPrinters', viewId],
    queryFn: async ({ signal }) => {
      try {
        return await api.getCloudDevices(signal);
      } catch (err) {
        if (err instanceof ApiError && err.status === 401) {
          void client.invalidateQueries({ queryKey: ['cloudStatus'] });
        }
        throw err;
      }
    },
    retry: false,
    gcTime: 0,
    refetchOnWindowFocus: false,
  });
  return (
    <div className="px-3 pb-3 text-sm text-bambu-gray" aria-live="polite">
      <div className="flex items-center justify-between gap-2">
        <span>
          {isFetching ? t('common.loading') : error ? t('profiles.cloudPrintersError')
            : <>{t('profiles.cloudPrinters')} · {data?.length ?? 0} · {canImport ? t('profiles.cloudStaged') : t('profiles.cloudPrintersReadOnly')}</>}
        </span>
        <Button size="sm" variant="secondary" disabled={isFetching} onClick={() => refetch()}>
          <RefreshCw className="h-4 w-4" />
          {error ? t('common.retry') : t('common.refresh')}
        </Button>
      </div>
      {!error && !isFetching && (
        <ul className="mt-2 grid gap-2 sm:grid-cols-2 xl:grid-cols-3">
          {data?.map(device => (
            <li key={device.dev_id} className="flex items-center justify-between gap-3 rounded bg-bambu-dark-secondary p-3">
              <div className="min-w-0">
                <div className="truncate font-medium text-white">{device.name}</div>
                <div className="text-xs">
                  {device.dev_product_name || device.dev_model_name} · …{device.dev_id.slice(-4)}
                </div>
                {canImport && (
                  <Registration serial={device.dev_id} registered={!!printers?.some(p => p.serial_number === device.dev_id.toUpperCase())} />
                )}
                {device.online && device.telemetry && (
                  <Telemetry key={dataUpdatedAt} info={device.telemetry} received={dataUpdatedAt} />
                )}
              </div>
              <span className={device.online ? 'text-bambu-green' : 'text-bambu-gray'}>
                {device.online ? t('spoolbuddy.status.online') : t('spoolbuddy.status.offline')}
              </span>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

function Telemetry({ info, received }: { info: NonNullable<CloudDevice['telemetry']>; received: number }) {
  const { t } = useTranslation();
  const [expired, setExpired] = useState(false);
  const expires = received + 15000 - info.age_ms;
  useEffect(() => {
    const timer = window.setTimeout(() => setExpired(true), Math.max(0, expires - Date.now()));
    return () => window.clearTimeout(timer);
  }, [expires]);
  if (expired || expires <= Date.now()) return null;
  const states: Record<string, string> = {
    idle: t('printers.status.idle'),
    printing: t('printers.status.printing'),
    paused: t('printers.status.paused'),
    completed: t('printers.status.finished'),
    failed: t('printers.status.error'),
  };
  return (
    <div className="mt-1 text-xs">
      <div>Open Bamboo · {states[info.state] ?? t('printers.status.unknown')}
        {info.progress != null && ' · ' + info.progress + '%'}
      </div>
      <div>{[
        info.nozzle != null && t('printers.temperatures.nozzle') + ' ' + info.nozzle + ' °C',
        info.bed != null && t('printers.temperatures.bed') + ' ' + info.bed + ' °C',
      ].filter(Boolean).join(' · ')}</div>
    </div>
  );
}

function Registration({ serial, registered }: { serial: string; registered: boolean }) {
  const { t } = useTranslation();
  const client = useQueryClient();
  const add = useMutation({
    mutationFn: api.importCloudPrinter,
    retry: false,
    onSuccess: () => client.invalidateQueries({ queryKey: ['printers'] }),
    onError: (err) => {
      if (err instanceof ApiError && err.status === 401) {
        void client.invalidateQueries({ queryKey: ['cloudStatus'] });
      }
    },
  });
  if (registered || add.isSuccess || (add.error instanceof ApiError && add.error.status === 409)) {
    return <span className="text-xs text-bambu-green">{t('profiles.cloudRegistered')}</span>;
  }
  return (
    <div className="mt-2">
      <Button size="sm" variant="secondary" disabled={add.isPending} onClick={() => add.mutate(serial)}>
        {t('printers.addPrinter')}
      </Button>
      {add.isError && <div role="alert" className="text-red-400">{t('common.error')} · {t('common.retry')}</div>}
    </div>
  );
}
