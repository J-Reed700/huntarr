/* Barrel module re-exporting shared drawers, pickers, and UI primitives. */
export {
  quoteArg,
  coverArt,
  coverArtUrl,
  statCard,
  debouncedInput,
  createTabs,
  scopedLoader,
  confirmBeetsRun,
  startLibraryJob,
  queueDownload,
  statusBadge,
  isJobActive,
  jobStartLabel,
  toastJobStart,
  jobWhenText,
  jobAgoText,
  idleBadge,
  CLEAR_SOURCE_EFFECT,
  modeBadge,
  covBar,
  qualityBadge,
  ownedBadge,
  field,
  logView,
  setLog,
  waitForJob,
} from "./_primitives.js";

export { openJob } from "./_jobs_drawer.js";

export { pickCandidates, pickYtMusic, candidateRow } from "./_pickers.js";

export {
  wantBadge,
  ownedOrWant,
  requestAlbum,
  requestBtn,
  openWant,
  editWant,
  openMbArtist,
} from "./_want_drawer.js";

export {
  openAlbum,
  openTrack,
  modifyDialog,
  removeDialog,
  blockButton,
  openRemoval,
  confirmUndoRemoval,
  undoRemoval,
} from "./_library_drawers.js";

export { openRematch } from "./_rematch_drawer.js";
