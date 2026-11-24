import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { App } from './App';
import { installGlobalUiFlightListeners, logUiEvent } from './api/uiLogger';
import { ErrorBoundary } from './components/ui/primitives';
import './styles/tokens.css';

installGlobalUiFlightListeners();
logUiEvent({
  category: 'lifecycle',
  level: 'INFO',
  component: 'Bootstrap',
  message: 'Frontend bootstrap initialized',
});

const root = document.getElementById('root');
if (root === null) {
  throw new Error('Root element #root not found in document');
}

createRoot(root).render(
  <StrictMode>
    <ErrorBoundary
      fallback={(error, reset) => (
        <div className="min-h-screen flex items-center justify-center bg-[#050507] p-6 text-[#f4f4f6]">
          <div
            role="alert"
            data-testid="root-error-boundary"
            className="max-w-lg w-full rounded-lg border border-rose-500/70 bg-[#0d0d12] p-6 shadow-2xl"
          >
            <h1 className="text-base font-semibold text-rose-400">
              Gladron Core encountered an unexpected error
            </h1>
            <p className="mt-2 text-xs text-zinc-400 break-words">{error.message}</p>
            <button
              type="button"
              onClick={reset}
              className="mt-4 cursor-pointer rounded bg-rose-600 px-3.5 py-1.5 text-xs font-medium text-white hover:bg-rose-500"
            >
              Reload interface
            </button>
          </div>
        </div>
      )}
    >
      <App />
    </ErrorBoundary>
  </StrictMode>
);
