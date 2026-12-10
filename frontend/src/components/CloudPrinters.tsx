import { useId, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { ChevronDown, Printer, RefreshCw } from 'lucide-react';
import { api, ApiError } from '../api/client';
import { Button } from './Button';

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
  const { data, isFetching, error, refetch } = useQuery({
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
            : <>{t('profiles.cloudPrinters')} · {data?.length ?? 0} · {t('profiles.cloudPrintersReadOnly')}</>}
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
