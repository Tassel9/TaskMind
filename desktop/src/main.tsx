import './index.css'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import React from 'react'
import ReactDOM from 'react-dom/client'

// The local App imports and configures the desktop RPC singleton. A server
// window must never load it, even if the remote server is unreachable.
const bridge = window.taskmind?.governed
const LocalApp = React.lazy(() => import('./App'))
const ServerApp = React.lazy(() => import('./governed/ServerApp'))
const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      refetchOnWindowFocus: false,
      retry: 1,
    },
  },
})

ReactDOM.createRoot(document.getElementById('root') as HTMLElement).render(
  <React.StrictMode>
    <React.Suspense fallback={null}>
      {bridge ? <ServerApp bridge={bridge} /> : (
        <QueryClientProvider client={queryClient}>
          <LocalApp />
        </QueryClientProvider>
      )}
    </React.Suspense>
  </React.StrictMode>,
)
