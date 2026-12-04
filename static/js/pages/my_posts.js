/* Show/hide the inline edit form of a post */
function toggleEditForm(postId) {
    const view = document.getElementById("post-content-" + postId);
    const form = document.getElementById("edit-form-" + postId);
    const editing = form.style.display !== "none";
    form.style.display = editing ? "none" : "block";
    view.style.display = editing ? "block" : "none";
}
document.querySelectorAll("[data-toggle-edit]").forEach(btn =>
    btn.addEventListener("click", () => toggleEditForm(btn.dataset.toggleEdit)));
