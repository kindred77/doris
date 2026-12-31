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

#pragma once

#include <mutex>
#include <roaring/roaring.hh>
#include <string>
#include <vector>

#include "core/block/columns_with_type_and_name.h"
#include "storage/index/index_iterator.h"

namespace doris::segment_v2 {

struct InListExperimentTerms {
    std::once_flag once;
    std::vector<std::string> values;
};

int in_list_test_mode(const IndexIterator* iterator);

Status evaluate_sorted_in(IndexIterator* iterator, const IndexFieldNameAndTypePair& column,
                          const std::vector<std::string>& terms, uint32_t rows, int mode,
                          roaring::Roaring& matches, bool& handled);

} // namespace doris::segment_v2
