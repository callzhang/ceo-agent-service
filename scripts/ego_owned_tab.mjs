// Allocate only the service tab. Unmanaged user tabs stay outside the SDK's
// managed-page budget and are preserved when the claim is released.
export async function openOwnedTab(spaceId, {listTaskSpaces, claimTaskSpace, taskSpace}) {
  const entry = (await listTaskSpaces()).find(space => space.id === spaceId);
  if (!entry || !["user", "agent"].includes(entry.ownership)) {
    throw Error("The configured Ego Lite workspace is unavailable");
  }
  const claimed = entry.ownership === "user";
  const task = claimed ? await claimTaskSpace(entry.id) : await taskSpace(entry.id);
  let page;
  async function close({pageClosed = false, keepPage = false} = {}) {
    try {
      if (page && !pageClosed && !keepPage) await page.close();
    } finally {
      if (claimed) await task.finish({keep: keepPage ? [page.label] : []});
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
