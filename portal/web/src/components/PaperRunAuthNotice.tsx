import { Link } from 'react-router-dom';
import type { PaperRunPublic } from '../types/paper';
import { selectPaperRunAuthBanner, selectStrandedPositionsView } from '../pages/paperRunAuthView';

export function PaperRunAuthNotice({ run }: { run: PaperRunPublic }) {
  const auth = selectPaperRunAuthBanner(run);
  const stranded = selectStrandedPositionsView(run);
  return (
    <>
      {auth && (
        <section role="alert" className="mt-3 rounded-lg border border-amber-500/50 bg-amber-50 p-3 text-sm text-amber-950 dark:bg-amber-950/30 dark:text-amber-200">
          <h2 className="font-semibold">{auth.title}</h2>
          <p>{auth.instruction}</p>
          {auth.settingsUrl && (
            <Link to={auth.settingsUrl} className="underline font-medium">{auth.settingsLabel}</Link>
          )}
        </section>
      )}
      {stranded && (
        <section role="alert" className="mt-3 rounded-lg border border-rose-500/50 bg-rose-50 p-3 text-sm text-rose-950 dark:bg-rose-950/30 dark:text-rose-200">
          <h2 className="font-semibold">{stranded.title}</h2>
          <p>{stranded.detail}</p>
          <ul className="list-disc pl-5">
            {stranded.positions.map((position) => <li key={position.id}>{position.label}</li>)}
          </ul>
        </section>
      )}
    </>
  );
}
