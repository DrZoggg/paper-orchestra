import unittest
from unittest.mock import Mock

from utils.formal_sources import FormalAbstractReader
from utils.literature_resolution import resolve_candidate
from test_literature_identity import OfflineTestCase, record, response


XML = '''<PubmedArticleSet><PubmedArticle><MedlineCitation><PMID>12345</PMID>
<Article><Journal><Title>Verified Journal</Title><JournalIssue><Volume>12</Volume></JournalIssue></Journal>
<ArticleTitle>Reliable cardiovascular evidence</ArticleTitle>
<Abstract><AbstractText Label="RESULTS">Observed formal evidence.</AbstractText><AbstractText Label="LIMITATIONS">Bounded population.</AbstractText></Abstract>
<AuthorList><Author><ForeName>Alice</ForeName><LastName>Example</LastName></Author></AuthorList>
</Article></MedlineCitation><PubmedData><ArticleIdList><ArticleId IdType="doi">10.5555/test</ArticleId>
<ArticleId IdType="pmc">PMC98765</ArticleId></ArticleIdList></PubmedData></PubmedArticle></PubmedArticleSet>'''


class OfficialSourceTests(OfflineTestCase):
    def xml_response(self, text=XML):
        result = response(); result.text = text; return result

    def test_default_library_automatically_reads_pubmed_and_preserves_full_evidence(self):
        session = Mock(); session.get.side_effect = [response(record(abstract=None)), self.xml_response()]
        result, receipt = resolve_candidate({"title": record()["title"], "doi": "10.5555/test"}, session=session)
        self.assertEqual(result["reading_status"], "abstract_available")
        self.assertIn("LIMITATIONS: Bounded population.", result["abstract"])
        self.assertEqual(result["abstract_source"]["provider"], "pubmed")
        self.assertEqual(receipt["formal_fallback_status"], "formal_abstract_available")
        self.assertEqual(session.get.call_count, 2)
        self.assertIn("efetch.fcgi", session.get.call_args.args[0])

    def test_formal_response_is_cached_without_skipping_unit_identity_checks(self):
        session = Mock(); session.get.return_value = self.xml_response()
        reader = FormalAbstractReader(session)
        self.assertEqual(reader.resolve(record()).status, "formal_abstract_available")
        self.assertEqual(reader.resolve(record(authors=[{"name": "Bob Different"}])).status, "candidate_author_conflict")
        self.assertEqual(session.get.call_count, 1)

    def test_true_abstract_absence_retains_pmc_route(self):
        xml = XML.replace('<Abstract><AbstractText Label="RESULTS">Observed formal evidence.</AbstractText><AbstractText Label="LIMITATIONS">Bounded population.</AbstractText></Abstract>', '')
        session = Mock(); session.get.side_effect = [self.xml_response(xml), response({"resultList": {"result": []}}), response({"resultList": {"result": []}})]
        result = FormalAbstractReader(session).resolve(record())
        self.assertEqual(result.status, "no_abstract")
        self.assertEqual(result.record["abstract"], "")
        self.assertEqual(result.record["full_text_sources"][0]["content_status"], "not_read")

    def test_wrong_doi_is_conflict_and_does_not_try_to_force_another_source(self):
        session = Mock(); session.get.return_value = self.xml_response(XML.replace('10.5555/test','10.5555/other'))
        self.assertEqual(FormalAbstractReader(session).resolve(record()).status, "identity_conflict")
        self.assertEqual(session.get.call_count, 1)

    def test_europepmc_doi_fallback_when_no_pmid_is_available(self):
        hit = {"source": "MED", "id": "12345", "doi": "10.5555/test", "title": record()["title"],
               "abstractText": "<h4>Results</h4><p>Official evidence.</p>",
               "authorList": {"author": [{"fullName": "Alice Example"}]}}
        session = Mock(); session.get.return_value = response({"resultList": {"result": [hit]}})
        paper = record(externalIds={"DOI": "10.5555/test"})
        result = FormalAbstractReader(session).resolve(paper)
        self.assertEqual(result.status, "formal_abstract_available")
        self.assertIn("Official evidence.", result.record["abstract"])
        self.assertEqual(result.record["abstract_source"]["provider"], "europe_pmc")

    def test_api_failure_is_not_abstract_absence(self):
        session = Mock(); session.get.return_value = response(status=429)
        result = FormalAbstractReader(session).resolve(record())
        self.assertEqual(result.status, "api_error")
        self.assertIsNone(result.record)
        self.assertTrue(all(a["status"] == "api_error" for a in result.attempts))

    def test_date_filtered_candidate_does_not_start_official_reader(self):
        session = Mock(); session.get.return_value = response(record(abstract=None))
        result, receipt = resolve_candidate({"title": record()["title"], "doi": "10.5555/test"}, "2026-11-01", session=session)
        self.assertIsNone(result)
        self.assertEqual(receipt["status"], "date_filtered")
        self.assertEqual(session.get.call_count, 1)


class PublishedDoiFallbackTests(OfflineTestCase):
    DOI = "10.5555/test"
    TITLE = "Reliable cardiovascular evidence"
    BYLINE = ["Alice Example", "Rina Patel", "Alice Example"]

    def responses(self):
        url = "https://doi.org/" + self.DOI
        work = dict(id="https://openalex.org/W42", title=self.TITLE, doi=url, ids={"doi": url},
                    primary_location={"doi": url, "version": "publishedVersion", "is_oa": True},
                    abstract_inverted_index={"Formal": [0], "evidence.": [1]},
                    authorships=[{"raw_author_name": name} for name in self.BYLINE])
        formal = dict(DOI=self.DOI, title=[self.TITLE], published={"date-parts": [[2026, 11]]},
                      author=[{"given": name.split()[0], "family": name.split()[-1]} for name in self.BYLINE],
                      license=[{"content-version": "vor", "URL": "https://creativecommons.org/licenses/by/4.0/",
                                "start": {"date-time": "2020-01-01T00:00:00Z"}}],
                      **{"container-title": ["Example Journal"]})
        return work, formal

    def test_explicit_doi_recovers_signed_publication_when_index_is_unavailable(self):
        work, formal = self.responses()
        session = Mock()
        session.get.side_effect = [response(status=429), response(work), response({"message": formal})]
        result, receipt = resolve_candidate({"doi": self.DOI}, "2026-12-07", session=session)
        self.assertEqual(result["authors"], self.BYLINE)
        self.assertEqual(result["publication_date"], "2026-11")
        self.assertEqual(result["abstract"], "Formal evidence.")
        self.assertEqual(result["provider_status"], {"semantic_scholar": "api_error"})
        self.assertEqual(receipt["attempts"][0]["http_status"], 429)
        self.assertEqual(result["identifiers"], {"doi": self.DOI})
        self.assertEqual(result["metadata_source"]["byline_source"]["provider"], "crossref")
        self.assertEqual(result["abstract_source"]["provider_reported_location_version"], "publishedVersion")
        self.assertNotIn("version", result["abstract_source"])

    def test_matched_index_without_abstract_recovers_verified_ordered_byline(self):
        work, formal = self.responses()
        item = record(abstract=None, authors=[{"name": "A. Example"}, {"name": "R. Patel"}],
                      externalIds={"DOI": self.DOI})
        session = Mock()
        session.get.side_effect = [response(item), response({"resultList": {"result": []}}),
                                   response(work), response({"message": formal})]
        result, receipt = resolve_candidate({"doi": self.DOI}, "2026-12-07", session=session)
        self.assertEqual(result["authors"], self.BYLINE)
        self.assertEqual(result["identifiers"]["s2_id"], item["paperId"])
        self.assertEqual(result["metadata_source"]["fields"], ["authors", "abstract"])
        self.assertEqual(result["abstract_source"]["provider"], "openalex")
        self.assertEqual(receipt["original_index_byline"], ["A. Example", "R. Patel"])

    def test_different_byline_does_not_promote_the_index_record(self):
        work, formal = self.responses()
        item = record(abstract=None, authors=[{"name": "Alice Example"}, {"name": "Bob Wrong"}],
                      externalIds={"DOI": self.DOI})
        session = Mock()
        session.get.side_effect = [response(item), response({"resultList": {"result": []}}),
                                   response(work), response({"message": formal})]
        result, receipt = resolve_candidate({"doi": self.DOI}, "2026-12-07", session=session)
        self.assertEqual(result["reading_status"], "pending_full_text")
        self.assertEqual(receipt["published_doi_source_checks"][0]["status"], "index_byline_conflict")

    def test_mismatch_or_incomplete_text_stops_before_crossref(self):
        for changes, expected in [
            ({"doi": "https://doi.org/10.5555/other"}, "identity_conflict"),
            ({"abstract_inverted_index": {"Broken": [2]}}, "no_complete_abstract"),
        ]:
            with self.subTest(status=expected):
                work, _ = self.responses()
                session = Mock()
                session.get.side_effect = [response(status=429), response({**work, **changes})]
                result, receipt = resolve_candidate({"doi": self.DOI}, "2026-12-07", session=session)
                self.assertIsNone(result)
                self.assertEqual(receipt["published_doi_attempt"]["status"], expected)
                self.assertEqual(session.get.call_count, 2)

    def test_month_precision_and_tdm_license_do_not_unlock_publication(self):
        for cutoff, tdm_only in [("2026-11-15", False), ("2026-12-07", True)]:
            work, formal = self.responses()
            if tdm_only:
                formal["license"][0]["content-version"] = "tdm"
            session = Mock()
            session.get.side_effect = [response(status=429), response(work), response({"message": formal})]
            result, receipt = resolve_candidate({"doi": self.DOI}, cutoff, session=session)
            self.assertIsNone(result)
            if tdm_only:
                self.assertEqual(receipt["published_doi_attempt"]["status"], "publication_date_venue_or_license_unconfirmed")
            else:
                self.assertEqual(receipt["published_doi_source_checks"][0]["status"], "date_unknown")


if __name__ == "__main__":
    unittest.main()
