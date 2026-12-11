// Allocate only the service tab. Unmanaged user tabs stay outside the SDK's
// managed-page budget and are preserved when the claim is released.
// The service works in the principal's own Ego Lite window, where they are
// signed in. Window ids change when Ego Lite restarts, so none is configured.
export async function openOwnedTab({listTaskSpaces, claimTaskSpace}) {
  const windows = (await listTaskSpaces())
    .filter(space => space.ownership === "user")
    .sort((left, right) => left.id - right.id);
  if (!windows.length) throw Error("Ego Lite has no open window of the principal");
  const task = await claimTaskSpace(windows[0].id);
  let page;
  async function close({pageClosed = false, keepPage = false} = {}) {
    try {
      if (page && !pageClosed && !keepPage) await page.close();
    } finally {
      await task.finish({keep: keepPage ? [page.label] : []});
    }
  }
  try {
    page = await task.newPage();
    return {page, close, otherTabs: async () => (await task.tabs()).filter(tab => tab.label !== page.label)};
  } catch (error) {
    await close();
    throw error;
  }
}
