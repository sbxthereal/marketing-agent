import unittest
from pilot.radar_constraints import domain_budget_hold


def reason(body, title='', **other):
    return domain_budget_hold(dict(title=title, body=body, **other))


class DomainBudgetTests(unittest.TestCase):
    def test_wix_owner_explicitly_needs_a_near_free_site_on_their_existing_domain(self):
        # Key original clauses from the Radar source reddit:t3_1yashdx.
        body = ("still got the domain though. honestly just looking for something dirt cheap or free "
                "to throw up a basic page. most folks just check our hours, location, and basic info anyway. "
                "anyone know good alternatives that still hook up easily with my domain without messing up dns?")
        self.assertIn('Pro or Max', reason(body, 'any cheap or free builders to replace wix website builder?'))
        self.assertIn('Pro or Max', reason(body))  # The body alone establishes both requirements.

    def test_explicit_hosting_budget_and_mandatory_domain(self):
        for text in (
            'I need a free website builder and must keep my existing domain.',
            'Can I publish the site for free on my own domain?',
            'We have no hosting budget. Can we point our domain to the site?',
            'My budget is $0. The custom domain is essential.',
            'Hosting has to be virtually free. I need my domain for launch.',
            'I want a free site builder. We have to use a domain we already own.',
            'I need free hosting. A custom domain is not optional. I must keep my own domain.',
            'I need free hosting and must use my own domain. I pay for my domain registration.',
            'I want a free website builder using my domain. I am not willing to pay for hosting.',
            'I need a free website builder using my domain. I can pay for hosting only if it is nearly free.',
        ):
            with self.subTest(text=text):
                self.assertIsNotNone(reason(text))

    def test_a_domain_and_an_ordinary_or_unspecified_price_do_not_establish_a_conflict(self):
        for text in (
            'I bought a domain. How do I build and publish our monthly event site on my domain?',
            'I want a website builder to use with my domain and can pay for a hosting plan.',
            'I want a website builder. My budget is $20/month. Can I connect my own domain?',
            'I need a cheaper site than Wix on my own domain.',
            'My registrar gave me a free domain. How can I use my domain for our website?',
            'I tried a free website builder last year. I want to connect my domain to my new site.',
            "I don't need free hosting. I already have a paid service and need to connect my own domain.",
            'I need free templates for my new site. I must keep my domain.',
            'I need a free trial before committing. I want to connect my existing domain.',
            'I need free time to work on my site. Can I use my own domain?',
            'Our website must be free for visitors. We need to use our domain.',
            'I need free options for images. I also want to keep my domain.',
            'I have no budget for advertising. How can I connect my domain?',
        ):
            with self.subTest(text=text):
                self.assertIsNone(reason(text))

    def test_ownership_or_a_future_optional_domain_is_not_a_mandatory_custom_domain(self):
        for text in (
            'I need a free website builder. I registered a domain last year.',
            'I need to build a free site with a domain for the first time.',
            'I need a free website builder. I might use my domain later.',
            'I need a free builder. It would be nice to use my domain but a subdomain is fine.',
            'I need free hosting. Do not need to connect my domain.',
            "I need a free builder that supports custom domains. A custom domain isn't necessary.",
            'I need a free website on my own domain if possible. The domain is optional.',
            'I need free hosting, ideally with my own domain.',
        ):
            with self.subTest(text=text):
                self.assertIsNone(reason(text))

    def test_existing_or_explicitly_acceptable_paid_hosting(self):
        for text in (
            'I want a free website builder on my domain, but I already have MeDo Pro.',
            'I was looking for free hosting to use with my own domain. A paid hosting plan is fine.',
            'I was searching for a free site builder. I need my domain and am happy to pay for hosting.',
        ):
            with self.subTest(text=text):
                self.assertIsNone(reason(text))

    def test_only_attributable_original_passages_count(self):
        for attributed in (
            '> I need free hosting on my own domain.',
            '&gt; I need free hosting on my own domain.',
            '```\nI need a free builder using my domain.\n```',
            'My friend said “I need free hosting on my own domain.”',
            'The testimonial says "I want free hosting on my own domain."',
            "Someone wrote 'I need free hosting on my own domain.'",
        ):
            with self.subTest(attributed=attributed):
                self.assertIsNone(reason(attributed+'\nI want to create a project showcase.',
                    operator_brief='They need a free site on their own domain.',
                    radar_why_useful='I need a free website builder on my own domain.',
                    discussion=[{'body':'I need a free website builder on my own domain.'}]))


if __name__ == '__main__':
    unittest.main()
