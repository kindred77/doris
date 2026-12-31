// Licensed to the Apache Software Foundation (ASF) under one
// or more contributor license agreements.  See the NOTICE file
// distributed with this work for additional information
// regarding copyright ownership.  The ASF licenses this file
// to you under the Apache License, Version 2.0 (the
// "License"); you may not use this file except in compliance
// with the License.  You may obtain a copy of the License at
//
//   http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing,
// software distributed under the License is distributed on an
// "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
// KIND, either express or implied.  See the License for the
// specific language governing permissions and limitations
// under the License.

suite("test_string_in_index_modes") {
    def tbl = "test_string_in_index_modes"
    sql "DROP TABLE IF EXISTS ${tbl}"
    try {
        sql """
            CREATE TABLE ${tbl} (
                id INT NOT NULL,
                k VARCHAR(64) NULL,
                INDEX idx_k (k) USING INVERTED
            ) DUPLICATE KEY(id)
            DISTRIBUTED BY HASH(id) BUCKETS 1
            PROPERTIES ("replication_num" = "1", "inverted_index_storage_format" = "V2")
        """
        sql """INSERT INTO ${tbl} VALUES
               (1, 'a'), (2, NULL), (3, '中文'), (4, 'a'), (5, 'z'), (6, 'other')"""
        sql "sync"

        // Run without cache first so earlier modes cannot mask a broken postings cursor.
        [false, true].each { cache ->
            (0..4).each { mode ->
                def hint = "SET_VAR(inverted_index_in_test_mode=${mode}, enable_inverted_index_query_cache=${cache})"
                def rows = sql """SELECT /*+ ${hint} */ id FROM ${tbl}
                                  WHERE k IN ('z', 'a', 'missing', 'a', '中文') ORDER BY id"""
                assertEquals([1, 3, 4, 5], rows.collect { it[0] as int })
                // A cached term must not include other terms from the previous union.
                def subset = sql """SELECT /*+ ${hint} */ id FROM ${tbl}
                                    WHERE k IN ('z', 'missing') ORDER BY id"""
                assertEquals([5], subset.collect { it[0] as int })
            }
        }
    } finally {
        sql "DROP TABLE IF EXISTS ${tbl}"
    }
}
