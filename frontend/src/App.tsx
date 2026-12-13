import { Navigate, Route, Routes } from "react-router-dom";
import ClusterPage from "./pages/ClusterPage";
import { useAuth } from "./store/auth";
import Layout from "./components/Layout";
import LoginPage from "./pages/LoginPage";
import DashboardPage from "./pages/DashboardPage";
import PanelsPage from "./pages/PanelsPage";
import OutboundsPage from "./pages/OutboundsPage";
import GroupsPage from "./pages/GroupsPage";
import UsersPage from "./pages/UsersPage";
import AnalyticsPage from "./pages/AnalyticsPage";
import PanelAnalyticsPage from "./pages/PanelAnalyticsPage";
import BackupPage from "./pages/BackupPage";
import WorkersPage from "./pages/WorkersPage";
import ResourceAlerts from "./pages/ResourceAlerts";
import SettingsPage from "./pages/SettingsPage";
import DocsAccessPage from "./pages/DocsAccessPage";
import ApiKeysPage from "./pages/ApiKeysPage";
import ConfigOrderPage from "./pages/ConfigOrderPage";
import ConfigLookupPage from "./pages/ConfigLookupPage";

function Private({ children }: { children: React.ReactNode }) {
  const token = useAuth((s) => s.token);
  if (!token) return <Navigate to="/login" replace />;
  return <>{children}</>;
}

export default function App() {
  return (
    <Routes>
      <Route path="/login" element={<LoginPage />} />
      <Route
        path="/"
        element={
          <Private>
            <Layout />
          </Private>
        }
      >
        <Route index element={<DashboardPage />} />
        <Route path="panels" element={<PanelsPage />} />
        <Route path="panels/:panelId/outbounds" element={<OutboundsPage />} />
        <Route path="groups" element={<GroupsPage />} />
        <Route path="users" element={<UsersPage />} />
        <Route path="analytics" element={<AnalyticsPage />} />
        <Route path="panel-analytics" element={<PanelAnalyticsPage />} />
        <Route path="configs" element={<Navigate to="/config-order" replace />} />
        <Route path="config-order" element={<ConfigOrderPage />} />
        <Route path="config-lookup" element={<ConfigLookupPage />} />
        <Route path="backup" element={<BackupPage />} />
        <Route path="workers" element={<WorkersPage />} />
        <Route path="resource-alerts" element={<ResourceAlerts />} />
        <Route path="cluster" element={<ClusterPage />} />
        <Route path="settings" element={<SettingsPage />} />
        <Route path="api-keys" element={<ApiKeysPage />} />
        <Route path="docs-access" element={<DocsAccessPage />} />
      </Route>
      <Route path="*" element={<Navigate to="/" replace />} />
    </Routes>
  );
}
