import { ReactNode } from "react";
import { Routes, Route, Navigate } from "react-router-dom";
import Sidebar, { MobileNav } from "./components/Sidebar";
import AccountsPage from "./pages/Accounts";
import UploadPage from "./pages/Upload";
import SchedulesPage from "./pages/Schedules";
import LoginPage from "./pages/Login";
import VideosPage from "./pages/Videos";
import FYPPage from "./pages/FYP";
import VideoLinkQueuePage from "./pages/VideoLinkQueue";
import ThoughtPage from "./pages/Thought";
import ProfilesPage from "./pages/Profiles";

const Narrow = ({ children }: { children: ReactNode }) => <div className="mx-auto max-w-6xl">{children}</div>;

export default function App() {
  return (
    <div className="flex min-h-screen bg-canvas">
      <Sidebar />
      <div className="flex min-w-0 flex-1 flex-col">
        <MobileNav />
        <main className="min-w-0 flex-1 p-3 sm:p-5">
          <Routes>
            <Route path="/" element={<Navigate to="/profiles" replace />} />
            <Route path="/profiles" element={<ProfilesPage />} />
            <Route path="/video-links" element={<VideoLinkQueuePage />} />
            <Route path="/accounts" element={<Narrow><AccountsPage /></Narrow>} />
            <Route path="/upload" element={<Narrow><UploadPage /></Narrow>} />
            <Route path="/schedules" element={<Narrow><SchedulesPage /></Narrow>} />
            <Route path="/login" element={<Narrow><LoginPage /></Narrow>} />
            <Route path="/login/:sessionId" element={<Narrow><LoginPage /></Narrow>} />
            <Route path="/videos" element={<Narrow><VideosPage /></Narrow>} />
            <Route path="/fyp" element={<Narrow><FYPPage /></Narrow>} />
            <Route path="/thought" element={<Narrow><ThoughtPage /></Narrow>} />
          </Routes>
        </main>
      </div>
    </div>
  );
}
