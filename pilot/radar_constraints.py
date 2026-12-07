"""Protect the private Radar fit and drafting paths from unsupported price claims."""
import re

from .radar_evidence import author_passages


# An owned domain is a paid-plan feature. The worker catalog verifies no price
# using which to promise that this feature meets a near-zero hosting budget.
_REASON = ('The author requires free or near-free site hosting with their own domain. '
           'MeDo custom domains require Pro or Max, and the catalog does not verify a price that meets that budget.')

_DOMAIN = (r"(?:(?:my|our)\s+(?:(?:own|existing|current|custom|personal)\s+){0,2}domain"
           r"|(?:(?:an?|the) )?(?:custom|existing|owned|personal) domain"
           r"|(?:a|the) domain (?:i|we) (?:already )?(?:own|bought|registered))\b")
_SITE = r"(?:website builders?|site builders?|web hosting|website hosting|site hosting|hosting|builders?|websites?|sites?|hosting plans?|website platforms?)\b"
_PRICE = (r"(?:dirt[- ]cheap|near[- ](?:zero|free)|nearly free|almost free|virtually free|basically free|next to nothing|"
          r"cheap or free|free or (?:(?:very |dirt[- ])?cheap|nearly free)|free|zero cost|no cost|\$0(?:\.00)?(?!\d|\.\d))")
_ASK = r"(?:need|want|would like|i'd like|require|looking for|searching for|any|is there|must find|only considering)\b"

_BUDGET = re.compile(
    rf"\b{_ASK}\s+(?:(?:an?|any|some|something|completely|totally|really)\s+){{0,3}}{_PRICE}\s+{_SITE}"
    rf"|\b{_ASK}\s+something\s+(?:dirt[- ]cheap|almost free|virtually free|near[- ](?:zero|free))\b[^.!?;]{{0,75}}?\b(?:page|website|site|hosting)\b"
    rf"|\b{_SITE}\s+(?:(?:has|have|needs?|must|should)\s+(?:to\s+)?be)\s+(?:completely\s+)?{_PRICE}(?![\w-])"
    rf"|\b(?:can i|can we|how (?:do|can) (?:i|we)|need to|want to|looking to)\s+(?:host|publish|put up|run)\b[^.!?;]{{0,45}}?\bfor free\b"
    rf"|\b(?:cannot|can't|won't|unable to)\s+(?:afford|pay for)\s+(?:a\s+)?(?:paid\s+)?{_SITE}"
    rf"|\b(?:zero|no|near[- ]zero|\$0)\s+(?:hosting|website|site|builder)\s+budget\b"
    rf"|\b(?:i have|we have|we've got|i've got) (?:zero|no|near[- ]zero) budget(?=\s*(?:$|[.!?,;]|for (?:a |the )?{_SITE}))"
    rf"|\b(?:my|our|hosting|site|website|monthly) budget\s+(?:is\s+|of\s+)?(?:zero|\$0(?:\.00)?(?!\d|\.\d))"
    rf"|\b(?:no|zero)\s+(?:monthly hosting fees?|hosting fees?|monthly subscription fees?)\b", re.I)

_DOMAIN_REQUEST = re.compile(
    rf"\b(?:connect|add|map|point|attach|link|bind|keep|retain|use|using|supports?|works?|hook up|publish|host|need|require)"
    rf"\s+(?:(?:to|on|with|easily|up|the site|it|still)\s+){{0,4}}{_DOMAIN}"
    rf"|\b(?:on|with|under)\s+{_DOMAIN}"
    rf"|\b{_DOMAIN}\s+(?:support\s+)?(?:is (?:essential|required|mandatory)|is a must|must work)", re.I)

# These explicit alternatives change the requirement. Ownership on its own
# and the ability to pay the registrar are both independent of hosting fees.
_OPTIONAL_DOMAIN = re.compile(
    r"\b(?:domain|domain support)\s+(?:is|would be|is only|is just) (?:optional|nice to have|a bonus)\b"
    r"|\b(?:domain|domain support)\s+(?:is not|isn't) (?:required|essential|necessary|a must)"
    rf"|\b(?:don't|do not|won't) need\s+(?:to (?:use|keep|connect)\s+)?{_DOMAIN}"
    rf"|\b(?:can (?:live|do) without|can skip|might (?:add|use)|maybe (?:add|use|connect))\s+{_DOMAIN}"
    rf"|\b(?:ideally|preferably) (?:with|using|on)\s+{_DOMAIN}|\b{_DOMAIN}\s+if possible"
    r"|\b(?:fine|ok(?:ay)?|happy) (?:using|with) (?:an? |the )?(?:free |platform |provided |hosted |default )?(?:subdomain|shared link|shareable (?:link|url))\b"
    r"|\b(?:subdomain|platform url|shareable link) (?:is|would be) (?:fine|ok(?:ay)?)\b", re.I)

_PAID_HOSTING = re.compile(
    r"\b(?:already (?:have|use|pay for|subscribe to)|(?:i'm|i am|we're|we are) (?:already )?on) (?:a |the )?medo (?:pro|max)\b"
    r"|\b(?:willing|happy|prepared) to (?:pay for|upgrade to) (?:a |the )?(?:paid |hosting |builder )?(?:hosting|plan|builder|subscription|pro|max)\b(?=\s*(?:[.!?;]|$|if (?:needed|necessary)))"
    r"|\b(?:a )?paid (?:hosting )?plan (?:is|would be) (?:fine|ok(?:ay)?|acceptable)\b"
    r"|\b(?:can|will|could) pay for (?:a |the )?(?:hosting|(?:paid |hosting )?plan|subscription)\b(?=\s*(?:[.!?;]|$|if (?:needed|necessary)))", re.I)

# Remove purposes for which 'free' describes something other than hosting.
_OTHER_FREE = re.compile(
    r"\bfree[- ](?:trial|time|template|consultation|download|credit|tier for visitors)s?\b"
    r"|\bfree (?:for|to) (?:all |my |our |the )?(?:visitors|customers|members|users|attendees)\b"
    r"|\b(?:zero|no) budget for (?:ads|advertising|marketing|designers?|developers?|a developer)\b", re.I)


def _affirmed(pattern, text):
    for match in pattern.finditer(text):
        before = text[max(0, match.start()-30):match.start()]
        if not re.search(r"\b(?:not|don't|do not|no longer|never)(?: really| necessarily)?\s+$", before):
            return True
    return False


def domain_budget_hold(post):
    """Return a review reason only for an attributable owned-domain and hosting-budget conflict."""
    passages = author_passages(post)
    text = '\n'.join(passages).lower().replace('’', "'")
    # Inline quotations can be someone else's words even within an author passage.
    text = re.sub(r'''“[^”]*”|"[^"]*"|`[^`]*`|(?<!\w)'(?=\S)[^\n]+?(?<=\S)'(?!\w)''', ' ', text)
    text = _OTHER_FREE.sub(' ', text)
    if _affirmed(_BUDGET, text) and _affirmed(_DOMAIN_REQUEST, text):
        if not _affirmed(_OPTIONAL_DOMAIN, text) and not _affirmed(_PAID_HOSTING, text):
            return _REASON
    return None
