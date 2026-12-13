import discord
import uuid
import datetime
import re

from storage import (
    get_users, upsert_user, get_accounts, save_accounts,
    get_campaigns, save_campaigns, get_subscriptions, save_subscriptions,
    get_keys, save_keys
)
from discord_api import validate_token
from crypto_utils import encrypt_token
from campaign_engine import start_dm_responder


async def get_effective_plan(discord_id: str):
    subs = await get_subscriptions()
    lifetime = next(
        (s for s in subs
         if s["discord_id"] == discord_id
         and s["plan"] == "lifetime"
         and s["status"] == "confirmed"), None)
    if lifetime:
        return "lifetime", {"accounts": 5, "image": True, "dm": True}

    active = next(
        (s for s in subs
         if s["discord_id"] == discord_id
         and s["status"] == "confirmed"), None)
    if active:
        plan = active["plan"]
        limits = {
            "v1": {"accounts": 1, "image": False, "dm": False},
            "v2": {"accounts": 3, "image": True, "dm": False},
            "v3": {"accounts": 5, "image": True, "dm": True},
        }.get(plan, {"accounts": 0, "image": False, "dm": False})
        return plan, limits

    users = await get_users()
    user_data = users.get(discord_id, {})
    if user_data.get("trial_active") and user_data.get("trial_expires_at"):
        try:
            trial_exp = datetime.datetime.fromisoformat(user_data["trial_expires_at"])
            if trial_exp.tzinfo is None:
                trial_exp = trial_exp.replace(tzinfo=datetime.UTC)
            if trial_exp > datetime.datetime.now(datetime.UTC):
                return "trial", {"accounts": 5, "image": True, "dm": True}
        except (ValueError, KeyError):
            pass
    return "free", {"accounts": 0, "image": False, "dm": False}


class RedeemModal(discord.ui.Modal):
    def __init__(self):
        super().__init__(title="Redeem License Key")
        self.add_item(discord.ui.InputText(
            label="License Key", placeholder="HUNTER-XXXX-XXXX-XXXX",
            style=discord.InputTextStyle.short))

    async def callback(self, interaction: discord.Interaction):
        key_str = self.children[0].value.strip().upper()
        if not re.match(r"^HUNTER-[A-F0-9]{4}-[A-F0-9]{4}-[A-F0-9]{4}$", key_str):
            await interaction.response.send_message(
                "Invalid key format. Use HUNTER-XXXX-XXXX-XXXX.", ephemeral=True)
            return
        keys = await get_keys()
        key_obj = next((k for k in keys if k["key"] == key_str), None)
        if not key_obj:
            await interaction.response.send_message("Key not found.", ephemeral=True)
            return
        if key_obj.get("redeemed_by"):
            await interaction.response.send_message(
                "This key has already been used.", ephemeral=True)
            return
        discord_id = str(interaction.user.id)
        plan = key_obj["plan"]
        if plan == "lifetime":
            expires_at = datetime.datetime(2099, 12, 31, 23, 59, 59, tzinfo=datetime.UTC)
        else:
            expires_at = datetime.datetime.now(datetime.UTC) + datetime.timedelta(days=30)
        subs = await get_subscriptions()
        sub_id = str(uuid.uuid4())
        subs.append({
            "id": sub_id, "discord_id": discord_id, "plan": plan,
            "amount": 0, "status": "confirmed",
            "created_at": datetime.datetime.now(datetime.UTC).isoformat(),
            "expires_at": expires_at.isoformat()})
        await save_subscriptions(subs)
        key_obj["redeemed_by"] = discord_id
        key_obj["redeemed_at"] = datetime.datetime.now(datetime.UTC).isoformat()
        await save_keys(keys)
        for s in subs:
            if s["discord_id"] == discord_id and s["id"] != sub_id and s["status"] == "confirmed":
                s["status"] = "expired"
        await save_subscriptions(subs)
        await interaction.response.send_message(
            f"✅ Key redeemed! You now have **{plan.upper()}** plan.", ephemeral=True)


class AddAccountModal(discord.ui.Modal):
    def __init__(self):
        super().__init__(title="Add Account")
        self.add_item(discord.ui.InputText(
            label="Discord Token", placeholder="Your token here",
            style=discord.InputTextStyle.long))

    async def callback(self, interaction: discord.Interaction):
        token = self.children[0].value.strip()
        user_info = await validate_token(token)
        if not user_info:
            await interaction.response.send_message(
                "Invalid token. Please check and try again.", ephemeral=True)
            return
        discord_id = str(interaction.user.id)
        _, limits = await get_effective_plan(discord_id)
        max_accounts = limits["accounts"]
        accounts = await get_accounts()
        if len([a for a in accounts if a["discord_id"] == discord_id]) >= max_accounts:
            await interaction.response.send_message(
                f"You have reached the account limit for your plan ({max_accounts}).",
                ephemeral=True)
            return
        if any(a["discord_user_id"] == user_info["id"] for a in accounts):
            await interaction.response.send_message(
                "This Discord account is already added.", ephemeral=True)
            return
        accounts.append({
            "id": str(uuid.uuid4()),
            "discord_id": discord_id,
            "discord_user_id": user_info["id"],
            "username": user_info.get("username", "unknown"),
            "email": user_info.get("email", ""),
            "encrypted_token": encrypt_token(token),
            "valid": True,
            "added_at": datetime.datetime.now(datetime.UTC).isoformat()})
        await save_accounts(accounts)
        await interaction.response.send_message("✅ Account added successfully!", ephemeral=True)


class NewCampaignModal(discord.ui.Modal):
    def __init__(self, campaign_type: str, account_id: str):
        super().__init__(title=f"New {campaign_type} Campaign")
        self.campaign_type = campaign_type
        self.account_id = account_id
        if campaign_type == "Channel Messaging":
            self.add_item(discord.ui.InputText(label="Campaign Name", placeholder="My Campaign", style=discord.InputTextStyle.short))
            self.add_item(discord.ui.InputText(label="Channel IDs (comma separated)", placeholder="123456789,987654321", style=discord.InputTextStyle.long))
            self.add_item(discord.ui.InputText(label="Messages (separate with ||)", placeholder="Hello || World!", style=discord.InputTextStyle.long))
            self.add_item(discord.ui.InputText(label="Image URLs (optional, || separated)", required=False, style=discord.InputTextStyle.long))
            self.add_item(discord.ui.InputText(label="Delay (seconds)", value="1", style=discord.InputTextStyle.short))
        else:
            self.add_item(discord.ui.InputText(label="Campaign Name", placeholder="My DM Auto-Reply", style=discord.InputTextStyle.short))
            self.add_item(discord.ui.InputText(label="Reply Messages (one per line)", placeholder="Hello!\nHow can I help?", style=discord.InputTextStyle.long))
            self.add_item(discord.ui.InputText(label="Keywords (comma separated, optional)", required=False, style=discord.InputTextStyle.long))

    async def callback(self, interaction: discord.Interaction):
        discord_id = str(interaction.user.id)
        if self.campaign_type == "Channel Messaging":
            name = self.children[0].value.strip()
            channels = [c.strip() for c in self.children[1].value.split(",") if c.strip()]
            if not channels:
                await interaction.response.send_message("Provide at least one channel ID.", ephemeral=True)
                return
            msgs = [m.strip() for m in self.children[2].value.split("||") if m.strip()]
            if not msgs:
                await interaction.response.send_message("Provide at least one message.", ephemeral=True)
                return
            img_str = self.children[3].value.strip()
            imgs = [u.strip() for u in img_str.split("||") if u.strip()] if img_str else []
            try:
                delay = int(self.children[4].value.strip())
                if delay < 1:
                    raise ValueError
            except ValueError:
                await interaction.response.send_message("Delay must be a positive integer.", ephemeral=True)
                return
            _, limits = await get_effective_plan(discord_id)
            if imgs and not limits["image"]:
                await interaction.response.send_message("Image attachments require V2+ or Lifetime.", ephemeral=True)
                return
            messages = []
            for i, m in enumerate(msgs):
                entry = {"content": m}
                if imgs and i < len(imgs):
                    entry["image_url"] = imgs[i]
                messages.append(entry)
            campaigns = await get_campaigns()
            campaigns.append({
                "id": str(uuid.uuid4()), "discord_id": discord_id,
                "account_id": self.account_id, "name": name, "type": "channel",
                "channels": channels, "messages": messages, "delay": delay,
                "status": "running", "messages_sent": 0, "messages_failed": 0,
                "created_at": datetime.datetime.now(datetime.UTC).isoformat()})
            await save_campaigns(campaigns)
            await interaction.response.send_message("✅ Campaign created and started!", ephemeral=True)
        else:
            _, limits = await get_effective_plan(discord_id)
            if not limits["dm"]:
                await interaction.response.send_message("DM Auto-Reply requires V3+ or Lifetime.", ephemeral=True)
                return
            name = self.children[0].value.strip()
            replies = [r.strip() for r in self.children[1].value.split("\n") if r.strip()]
            if not replies:
                await interaction.response.send_message("Provide at least one reply.", ephemeral=True)
                return
            kw_str = self.children[2].value.strip()
            keywords = [k.strip().lower() for k in kw_str.split(",") if k.strip()] if kw_str else []
            campaigns = await get_campaigns()
            campaigns.append({
                "id": str(uuid.uuid4()), "discord_id": discord_id,
                "account_id": self.account_id, "name": name,
                "type": "dm_auto_reply", "messages": replies, "keywords": keywords,
                "status": "running", "replied_count": 0, "last_replied_id": None,
                "created_at": datetime.datetime.now(datetime.UTC).isoformat()})
            await save_campaigns(campaigns)
            await start_dm_responder(discord_id)
            await interaction.response.send_message("✅ DM Auto-Reply started!", ephemeral=True)


class EditChannelCampaignModal(discord.ui.Modal):
    def __init__(self, campaign: dict):
        super().__init__(title=f"Edit: {campaign['name']}")
        self.campaign_id = campaign["id"]
        self.add_item(discord.ui.InputText(label="Campaign Name", value=campaign["name"], style=discord.InputTextStyle.short))
        self.add_item(discord.ui.InputText(label="Channel IDs (comma separated)", value=", ".join(campaign.get("channels", [])), style=discord.InputTextStyle.long))
        self.add_item(discord.ui.InputText(label="Messages (separate with ||)", value=" || ".join(m["content"] for m in campaign.get("messages", [])), style=discord.InputTextStyle.long))
        image_urls = [m.get("image_url", "") for m in campaign.get("messages", []) if m.get("image_url")]
        self.add_item(discord.ui.InputText(label="Image URLs (optional, || separated)", value=" || ".join(image_urls), required=False, style=discord.InputTextStyle.long))
        self.add_item(discord.ui.InputText(label="Delay (seconds)", value=str(campaign.get("delay", 1)), style=discord.InputTextStyle.short))

    async def callback(self, interaction: discord.Interaction):
        discord_id = str(interaction.user.id)
        name = self.children[0].value.strip()
        channels = [c.strip() for c in self.children[1].value.split(",") if c.strip()]
        msgs = [m.strip() for m in self.children[2].value.split("||") if m.strip()]
        if not channels or not msgs:
            await interaction.response.send_message("Channels and messages required.", ephemeral=True)
            return
        img_str = self.children[3].value.strip()
        imgs = [u.strip() for u in img_str.split("||") if u.strip()] if img_str else []
        try:
            delay = int(self.children[4].value.strip())
            if delay < 1:
                raise ValueError
        except ValueError:
            await interaction.response.send_message("Delay must be positive integer.", ephemeral=True)
            return
        _, limits = await get_effective_plan(discord_id)
        if imgs and not limits["image"]:
            await interaction.response.send_message("Image attachments require V2+ or Lifetime.", ephemeral=True)
            return
        messages = []
        for i, m in enumerate(msgs):
            entry = {"content": m}
            if imgs and i < len(imgs):
                entry["image_url"] = imgs[i]
            messages.append(entry)
        campaigns = await get_campaigns()
        for c in campaigns:
            if c["id"] == self.campaign_id:
                c.update({"name": name, "channels": channels, "messages": messages, "delay": delay})
                if c["status"] in ("completed", "failed"):
                    c.update({"status": "idle", "messages_sent": 0, "messages_failed": 0})
                break
        await save_campaigns(campaigns)
        await interaction.response.send_message("✅ Campaign updated.", ephemeral=True)


class EditDMCampaignModal(discord.ui.Modal):
    def __init__(self, campaign: dict):
        super().__init__(title=f"Edit: {campaign['name']}")
        self.campaign_id = campaign["id"]
        self.add_item(discord.ui.InputText(label="Campaign Name", value=campaign["name"], style=discord.InputTextStyle.short))
        self.add_item(discord.ui.InputText(label="Reply Messages (one per line)", value="\n".join(campaign.get("messages", [])), style=discord.InputTextStyle.long))
        self.add_item(discord.ui.InputText(label="Keywords (comma separated, optional)", value=", ".join(campaign.get("keywords", [])), required=False, style=discord.InputTextStyle.long))

    async def callback(self, interaction: discord.Interaction):
        name = self.children[0].value.strip()
        replies = [r.strip() for r in self.children[1].value.split("\n") if r.strip()]
        if not replies:
            await interaction.response.send_message("At least one reply required.", ephemeral=True)
            return
        kw_str = self.children[2].value.strip()
        keywords = [k.strip().lower() for k in kw_str.split(",") if k.strip()] if kw_str else []
        campaigns = await get_campaigns()
        for c in campaigns:
            if c["id"] == self.campaign_id:
                c.update({"name": name, "messages": replies, "keywords": keywords})
                if c["status"] in ("completed", "failed"):
                    c.update({"status": "idle", "replied_count": 0, "last_replied_id": None})
                break
        await save_campaigns(campaigns)
        await interaction.response.send_message("✅ Campaign updated.", ephemeral=True)


class PanelView(discord.ui.View):
    def __init__(self, discord_id: str):
        super().__init__(timeout=None)
        self.discord_id = discord_id

    async def get_embed(self):
        plan, limits = await get_effective_plan(self.discord_id)
        users = await get_users()
        user_data = users.get(self.discord_id, {})
        accounts = await get_accounts()
        user_accounts = [a for a in accounts if a["discord_id"] == self.discord_id]
        campaigns = await get_campaigns()
        user_campaigns = [c for c in campaigns if c["discord_id"] == self.discord_id]
        subs = await get_subscriptions()
        active_sub = next((s for s in subs if s["discord_id"] == self.discord_id and s["status"] == "confirmed"), None)

        embed = discord.Embed(title="Hunter's Auto ADV - Dashboard", color=0x00ff00)
        embed.add_field(name="Current Plan", value=plan.upper(), inline=True)
        if active_sub and active_sub["plan"] != "lifetime":
            try:
                expiry = datetime.datetime.fromisoformat(active_sub["expires_at"])
                if expiry.tzinfo is None:
                    expiry = expiry.replace(tzinfo=datetime.UTC)
                embed.add_field(name="Expires", value=f"<t:{int(expiry.timestamp())}:R>", inline=True)
            except (ValueError, KeyError):
                embed.add_field(name="Expires", value="Unknown", inline=True)
        elif plan == "lifetime":
            embed.add_field(name="Expires", value="Never", inline=True)
        elif user_data.get("trial_active") and user_data.get("trial_expires_at"):
            try:
                te = datetime.datetime.fromisoformat(user_data["trial_expires_at"])
                if te.tzinfo is None:
                    te = te.replace(tzinfo=datetime.UTC)
                if te > datetime.datetime.now(datetime.UTC):
                    embed.add_field(name="Trial Expires", value=f"<t:{int(te.timestamp())}:R>", inline=True)
            except (ValueError, KeyError):
                pass

        embed.add_field(name="Accounts", value=f"{len(user_accounts)}/{limits['accounts']}", inline=True)
        embed.add_field(name="Campaigns", value=len(user_campaigns), inline=True)
        st = {k: sum(1 for c in user_campaigns if c["status"] == k) for k in ("running", "paused", "completed", "failed")}
        embed.add_field(name="Running/Paused/Completed/Failed", value=f"{st['running']}/{st['paused']}/{st['completed']}/{st['failed']}", inline=False)
        sent = sum(c.get("messages_sent", 0) for c in user_campaigns if c["type"] == "channel")
        failed = sum(c.get("messages_failed", 0) for c in user_campaigns if c["type"] == "channel")
        embed.add_field(name="Total Sent / Failed", value=f"{sent} / {failed}", inline=True)
        return embed

    @discord.ui.button(label="Redeem Key", style=discord.ButtonStyle.primary, row=0)
    async def redeem_button(self, button, interaction):
        await interaction.response.send_modal(RedeemModal())

    @discord.ui.button(label="Free Trial (10 min V3)", style=discord.ButtonStyle.secondary, row=0)
    async def trial_button(self, button, interaction):
        discord_id = str(interaction.user.id)
        users = await get_users()
        data = users.get(discord_id, {})
        if data.get("trial_used"):
            await interaction.response.send_message("You already used your trial.", ephemeral=True)
            return
        if data.get("trial_active"):
            await interaction.response.send_message("Trial already active.", ephemeral=True)
            return
        expiry = datetime.datetime.now(datetime.UTC) + datetime.timedelta(minutes=10)
        await upsert_user(discord_id, {"trial_active": True, "trial_expires_at": expiry.isoformat(), "trial_used": False})
        await interaction.response.send_message("✅ Trial activated for 10 min!", ephemeral=True)

    @discord.ui.button(label="Plans & Buy", style=discord.ButtonStyle.blurple, row=0)
    async def plans_button(self, button, interaction):
        embed = discord.Embed(title="Plans & Pricing", color=0x9b59b6)
        embed.add_field(name="Free", value="0 accounts, basic features", inline=False)
        embed.add_field(name="V1 ($3/month)", value="1 account", inline=False)
        embed.add_field(name="V2 ($5/month)", value="3 accounts, image attachments", inline=False)
        embed.add_field(name="V3 ($7/month)", value="5 accounts, image attachments, DM auto-reply", inline=False)
        embed.add_field(name="Lifetime ($30)", value="5 accounts, all features", inline=False)
        embed.add_field(name="How to buy", value="Contact an admin.", inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @discord.ui.button(label="Refresh", style=discord.ButtonStyle.gray, row=0)
    async def refresh_button(self, button, interaction):
        await interaction.response.edit_message(embed=await self.get_embed(), view=self)

    async def add_full_buttons(self):
        plan, _ = await get_effective_plan(self.discord_id)
        users = await get_users()
        data = users.get(self.discord_id, {})
        if plan == "free" and not data.get("trial_active"):
            return
        self.add_item(MyAccountsButton(self.discord_id))
        self.add_item(MyCampaignsButton(self.discord_id))
        self.add_item(AddAccountButton(self.discord_id))
        self.add_item(NewCampaignButton(self.discord_id))

    async def interaction_check(self, interaction):
        return str(interaction.user.id) == self.discord_id


class MyAccountsButton(discord.ui.Button):
    def __init__(self, discord_id):
        super().__init__(label="My Accounts", style=discord.ButtonStyle.blurple, row=1)
        self.discord_id = discord_id

    async def callback(self, interaction):
        accounts = await get_accounts()
        ua = [a for a in accounts if a["discord_id"] == self.discord_id]
        if not ua:
            await interaction.response.send_message("No accounts.", ephemeral=True)
            return
        embed = discord.Embed(title="My Accounts", color=0x00ff00)
        for acc in ua[:25]:
            status = "✅ Online" if acc.get("valid") else "❌ Invalid"
            embed.add_field(name=acc["username"], value=f"ID: `{acc['discord_user_id']}`\nStatus: {status}", inline=False)
        view = discord.ui.View()
        view.add_item(AccountDeleteSelect(ua[:25], self.discord_id))
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)


class AccountDeleteSelect(discord.ui.Select):
    def __init__(self, accounts, discord_id):
        options = [discord.SelectOption(label=f"{a['username']} ({a['discord_user_id']})"[:100], value=a["id"]) for a in accounts]
        super().__init__(placeholder="Select account to delete", min_values=1, max_values=1, options=options)
        self.discord_id = discord_id

    async def callback(self, interaction):
        accounts = await get_accounts()
        accounts = [a for a in accounts if a["id"] != self.values[0]]
        await save_accounts(accounts)
        await interaction.response.send_message("✅ Deleted.", ephemeral=True)


class MyCampaignsButton(discord.ui.Button):
    def __init__(self, discord_id):
        super().__init__(label="My Campaigns", style=discord.ButtonStyle.blurple, row=1)
        self.discord_id = discord_id

    async def callback(self, interaction):
        campaigns = await get_campaigns()
        uc = [c for c in campaigns if c["discord_id"] == self.discord_id]
        if not uc:
            await interaction.response.send_message("No campaigns.", ephemeral=True)
            return
        embed = discord.Embed(title="My Campaigns", color=0x00ff00)
        for c in uc[:25]:
            emoji = {"idle": "⏸️", "running": "▶️", "paused": "⏸️", "completed": "✅", "failed": "❌"}.get(c["status"], "❓")
            sent = c.get("messages_sent", 0) if c["type"] == "channel" else c.get("replied_count", 0)
            failed = c.get("messages_failed", 0) if c["type"] == "channel" else 0
            embed.add_field(name=f"{c['name']} {emoji}", value=f"Type: {c['type']}\nSent: {sent}, Failed: {failed}\nStatus: {c['status']}", inline=False)
        view = discord.ui.View()
        pf = [c for c in uc if c["status"] in ("paused", "failed")]
        if pf:
            view.add_item(ResumeCampaignSelect(pf[:25], self.discord_id))
        if any(c["status"] == "running" for c in uc):
            view.add_item(PauseAllButton(self.discord_id))
        view.add_item(EditCampaignSelect(uc[:25], self.discord_id))
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)


class EditCampaignSelect(discord.ui.Select):
    def __init__(self, campaigns, discord_id):
        options = [discord.SelectOption(label=f"{c['name']} ({c['status']})"[:100], value=c["id"]) for c in campaigns]
        super().__init__(placeholder="Select campaign to edit", min_values=1, max_values=1, options=options)
        self.discord_id = discord_id

    async def callback(self, interaction):
        campaigns = await get_campaigns()
        campaign = next((c for c in campaigns if c["id"] == self.values[0]), None)
        if not campaign or campaign["discord_id"] != self.discord_id:
            await interaction.response.send_message("Not found.", ephemeral=True)
            return
        if campaign["type"] == "channel":
            await interaction.response.send_modal(EditChannelCampaignModal(campaign))
        else:
            await interaction.response.send_modal(EditDMCampaignModal(campaign))


class ResumeCampaignSelect(discord.ui.Select):
    def __init__(self, campaigns, discord_id):
        options = [discord.SelectOption(label=f"{c['name']} ({c['status']})"[:100], value=c["id"]) for c in campaigns]
        super().__init__(placeholder="Select campaign to resume", min_values=1, max_values=1, options=options)
        self.discord_id = discord_id

    async def callback(self, interaction):
        campaigns = await get_campaigns()
        target = None
        for c in campaigns:
            if c["id"] == self.values[0]:
                c["status"] = "running"
                target = c
                break
        await save_campaigns(campaigns)
        if target and target["type"] == "dm_auto_reply":
            await start_dm_responder(self.discord_id)
        await interaction.response.send_message("✅ Resumed.", ephemeral=True)


class PauseAllButton(discord.ui.Button):
    def __init__(self, discord_id):
        super().__init__(label="Pause All Running", style=discord.ButtonStyle.red, row=1)
        self.discord_id = discord_id

    async def callback(self, interaction):
        campaigns = await get_campaigns()
        for c in campaigns:
            if c["discord_id"] == self.discord_id and c["status"] == "running":
                c["status"] = "paused"
        await save_campaigns(campaigns)
        await interaction.response.send_message("✅ All paused.", ephemeral=True)


class AddAccountButton(discord.ui.Button):
    def __init__(self, discord_id):
        super().__init__(label="Add Account", style=discord.ButtonStyle.success, row=2)
        self.discord_id = discord_id

    async def callback(self, interaction):
        await interaction.response.send_modal(AddAccountModal())


class NewCampaignButton(discord.ui.Button):
    def __init__(self, discord_id):
        super().__init__(label="New Campaign", style=discord.ButtonStyle.success, row=2)
        self.discord_id = discord_id

    async def callback(self, interaction):
        accounts = await get_accounts()
        ua = [a for a in accounts if a["discord_id"] == self.discord_id and a.get("valid")]
        if not ua:
            await interaction.response.send_message("Need at least one valid account.", ephemeral=True)
            return
        view = discord.ui.View()
        view.add_item(CampaignTypeSelect(ua, self.discord_id))
        await interaction.response.send_message("Select campaign type:", view=view, ephemeral=True)


class CampaignTypeSelect(discord.ui.Select):
    def __init__(self, accounts, discord_id):
        options = [
            discord.SelectOption(label="Channel Messaging", value="channel"),
            discord.SelectOption(label="DM Auto-Reply", value="dm_auto_reply"),
        ]
        super().__init__(placeholder="Choose campaign type", min_values=1, max_values=1, options=options)
        self.accounts = accounts
        self.discord_id = discord_id

    async def callback(self, interaction):
        view = discord.ui.View()
        view.add_item(AccountSelectForCampaign(self.accounts, self.values[0], self.discord_id))
        await interaction.response.edit_message(content="Select the account:", view=view)


class AccountSelectForCampaign(discord.ui.Select):
    def __init__(self, accounts, campaign_type, discord_id):
        options = [discord.SelectOption(label=f"{a['username']} ({a['discord_user_id']})"[:100], value=a["id"]) for a in accounts]
        super().__init__(placeholder="Choose account", min_values=1, max_values=1, options=options)
        self.campaign_type = campaign_type
        self.discord_id = discord_id

    async def callback(self, interaction):
        if self.campaign_type == "channel":
            await interaction.response.send_modal(NewCampaignModal("Channel Messaging", self.values[0]))
        else:
            _, limits = await get_effective_plan(self.discord_id)
            if not limits["dm"]:
                await interaction.response.send_message("DM Auto-Reply requires V3+ or Lifetime.", ephemeral=True)
                return
            await interaction.response.send_modal(NewCampaignModal("DM Auto-Reply", self.values[0]))