import React from "react";
import ReactDOM from "react-dom/client";
import App from "./App";
import Login from "./pages/Login";
import Setup from "./pages/Setup";
import { RemoteProvider } from "./remote";
import { ProvidersProvider } from "./useProviders";
import { I18nProvider } from "./i18n";
import { ToastProvider } from "./components/Toast";
import { ConfirmProvider } from "./components/ConfirmDialog";
import { ContextMenuProvider } from "./components/ui/ContextMenu";
import "./styles.css";

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <I18nProvider>
      <ToastProvider>
        <ConfirmProvider>
          <ContextMenuProvider>
            {/* /login and /setup are served without an active app session. */}
            {location.pathname === "/login" ? (
              <Login />
            ) : location.pathname === "/setup" ? (
              <Setup />
            ) : (
              <RemoteProvider>
                <ProvidersProvider>
                  <App />
                </ProvidersProvider>
              </RemoteProvider>
            )}
          </ContextMenuProvider>
        </ConfirmProvider>
      </ToastProvider>
    </I18nProvider>
  </React.StrictMode>,
);
